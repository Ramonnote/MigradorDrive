# -*- coding: utf-8 -*-
"""Migrador OneDrive -> Google Drive (uso pessoal).
Os arquivos passam pelo PC em pedacos e NAO ocupam disco.
Retoma de onde parou se fechar ou a internet cair.
"""
import os, sys, json, time, sqlite3, threading, queue, shutil, csv, ctypes, subprocess, webbrowser
from datetime import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import requests, msal
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request as GRequest

BASE = os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    """Pasta de dados do usuario (config/DB/tokens/log). MIGRADOR_HOME sobrescreve."""
    env = os.environ.get("MIGRADOR_HOME")
    if env:
        return env
    if sys.platform.startswith("win"):
        return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "MigradorDrive")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~/Library/Application Support"), "MigradorDrive")
    return os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), "migrador-drive")


DATA_DIR = _data_dir()
os.makedirs(DATA_DIR, exist_ok=True)


def _data_file(name, move=False):
    """Usa DATA_DIR; se ainda nao existe la, migra o legado que vivia ao lado do .py.
    Tokens usam move=True: depois de migrados nao resta copia no projeto, entao o
    logout (que apaga o arquivo de dados) nao e revertido na abertura seguinte."""
    dest = os.path.join(DATA_DIR, name)
    legacy = os.path.join(BASE, name)
    if not os.path.exists(dest) and os.path.exists(legacy):
        try:
            if move:
                shutil.move(legacy, dest)
            else:
                shutil.copyfile(legacy, dest)
        except Exception:
            pass
    return dest


def _restrict(path):
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


CFG_FILE = _data_file("config.json")
MS_CACHE = _data_file("ms_token.json", move=True)
G_TOKEN = _data_file("google_token.json", move=True)
DB_FILE = _data_file("estado.db")
REPORT = os.path.join(DATA_DIR, "relatorio_falhas.csv")
LOG_FILE = os.path.join(DATA_DIR, "migrador.log")
G_SECRET_USER = os.path.join(DATA_DIR, "google_client_secret.json")
G_SECRET_BUNDLED = os.path.join(BASE, "google_client_secret.json")  # mantenedor: NAO versionar (ver .gitignore)
G_SECRET = G_SECRET_USER


def google_secret_path():
    if os.path.exists(G_SECRET_USER):
        return G_SECRET_USER
    if os.path.exists(G_SECRET_BUNDLED):
        return G_SECRET_BUNDLED
    return None


# App Microsoft publico do mantenedor (Client ID nao e segredo; pode ser trocado no config.json, sem UI publica).
DEFAULT_MS_CLIENT_ID = "14464c5e-fdfc-43f5-87c9-43604f7b6c2e"

GRAPH = "https://graph.microsoft.com/v1.0"
MS_SCOPES = ["Files.Read.All"]
G_SCOPES = ["https://www.googleapis.com/auth/drive.file"]  # restrito: so arquivos/pastas criados pelo app
G_FILES = "https://www.googleapis.com/drive/v3/files"
G_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
CHUNK = 16 * 1024 * 1024  # multiplo de 256 KiB
ROOT_FILES = "(arquivos soltos na raiz)"
ITEM_UPSERT = """INSERT INTO items(path,kind,size,od_id,status,msg,mtime) VALUES(?,?,?,?,?,?,?)
    ON CONFLICT(path) DO UPDATE SET kind=excluded.kind, size=excluded.size,
    od_id=excluded.od_id, mtime=excluded.mtime,
    status=CASE WHEN items.status='skipped' THEN 'skipped'
                WHEN items.status='done' AND items.size=excluded.size THEN 'done'
                ELSE 'pending' END,
    msg=CASE WHEN items.status='skipped' THEN excluded.msg
             WHEN items.status='done' AND items.size=excluded.size THEN items.msg
             ELSE NULL END"""


IS_WIN = sys.platform.startswith("win")
_awake_proc = None


def keep_awake(on):
    """Impede (on=True) ou libera (on=False) o computador de dormir durante a migracao."""
    global _awake_proc
    try:
        if IS_WIN:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)
        elif on:
            if shutil.which("systemd-inhibit") and _awake_proc is None:
                _awake_proc = subprocess.Popen(
                    ["systemd-inhibit", "--what=sleep:idle", "--who=Migrador",
                     "--why=Migracao de arquivos em andamento", "sleep", "infinity"])
        elif _awake_proc is not None:
            _awake_proc.terminate()
            _awake_proc = None
    except Exception:
        pass


def open_file(path):
    """Abre um arquivo com o programa padrao do sistema."""
    try:
        if IS_WIN:
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


class Stopped(Exception):
    pass


class Fatal(Exception):
    pass


class Restart(Exception):
    pass


def load_cfg():
    try:
        with open(CFG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(c):
    with open(CFG_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=2)


def esc(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def fmt_gb(b):
    return f"{b / 1024 ** 3:.2f} GB"


# ---------------- Banco de estado ----------------
class DB:
    def __init__(self):
        self.lock = threading.Lock()
        self.c = sqlite3.connect(DB_FILE, check_same_thread=False)
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, path TEXT UNIQUE, kind TEXT,
            size INTEGER, od_id TEXT, status TEXT, msg TEXT);
        CREATE TABLE IF NOT EXISTS folders(path TEXT PRIMARY KEY, gid TEXT);
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)
        cols = [r[1] for r in self.c.execute("PRAGMA table_info(items)")]
        if "mtime" not in cols:
            self.c.execute("ALTER TABLE items ADD COLUMN mtime TEXT")
        self.c.commit()

    def q(self, sql, args=(), commit=False):
        with self.lock:
            cur = self.c.execute(sql, args)
            rows = cur.fetchall()
            if commit:
                self.c.commit()
            return rows

    def many(self, sql, rows):
        with self.lock:
            self.c.executemany(sql, rows)
            self.c.commit()


# ---------------- Microsoft ----------------
class MS:
    def __init__(self, client_id):
        self.cache = msal.SerializableTokenCache()
        if os.path.exists(MS_CACHE):
            with open(MS_CACHE, encoding="utf-8") as f:
                self.cache.deserialize(f.read())
        self.app = msal.PublicClientApplication(
            client_id, authority="https://login.microsoftonline.com/consumers",
            token_cache=self.cache)
        self.lock = threading.Lock()

    def _save(self):
        if self.cache.has_state_changed:
            with open(MS_CACHE, "w", encoding="utf-8") as f:
                f.write(self.cache.serialize())
            _restrict(MS_CACHE)

    def connected(self):
        return bool(self.app.get_accounts())

    def login(self, notify=print):
        flow = self.app.initiate_device_flow(MS_SCOPES)
        if "user_code" not in flow:
            raise RuntimeError(flow.get("error_description", "Falha ao iniciar login Microsoft"))
        notify("MICROSOFT: abra https://www.microsoft.com/link e digite o código: %s  (entre com a conta do OneDrive PESSOAL)" % flow["user_code"])
        try:
            import webbrowser
            webbrowser.open(flow["verification_uri"])
        except Exception:
            pass
        r = self.app.acquire_token_by_device_flow(flow)
        if "access_token" not in r:
            raise RuntimeError(r.get("error_description", "Falha no login Microsoft"))
        self._save()

    def token(self):
        with self.lock:
            accts = self.app.get_accounts()
            if not accts:
                raise Fatal("Entre no OneDrive primeiro.")
            r = self.app.acquire_token_silent(MS_SCOPES, account=accts[0])
            if not r or "access_token" not in r:
                raise Fatal("A sessão da Microsoft expirou. Clique em 'Entrar no OneDrive' de novo.")
            self._save()
            return r["access_token"]

    def logout(self):
        # Revoga o refresh token (best-effort) e apaga o cache local: o proximo
        # login precisa passar pelo device flow e aprovar de novo no navegador.
        try:
            raw = json.loads(self.cache.serialize() or "{}")
            stack, seen = [raw], []
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    if cur.get("credentialType") == "RefreshToken" and cur.get("secret"):
                        seen.append(cur["secret"])
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)
            for tok in seen:
                requests.post("https://login.microsoftonline.com/consumers/oauth2/v2.0/revoke",
                              data={"token": tok, "client_id": self.app.client_id}, timeout=30)
        except Exception:
            pass
        # apaga tambem a copia legada ao lado do .py, senao _data_file a restaura no proximo start
        for f in (MS_CACHE, os.path.join(BASE, "ms_token.json")):
            try:
                if os.path.exists(f):
                    os.remove(f)
            except Exception:
                pass
        self.cache = msal.SerializableTokenCache()
        self.app = msal.PublicClientApplication(
            self.app.client_id, authority="https://login.microsoftonline.com/consumers",
            token_cache=self.cache)

    def get(self, url, params=None, tries=7):
        for i in range(tries):
            try:
                r = requests.get(url, params=params, timeout=60,
                                 headers={"Authorization": "Bearer " + self.token()})
            except requests.RequestException:
                time.sleep(min(60, 2 ** i))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(120, int(r.headers.get("Retry-After", 2 ** i))))
                continue
            return r
        raise RuntimeError("Microsoft nao respondeu: " + url)


# ---------------- Google ----------------
class G:
    def __init__(self):
        self.lock = threading.Lock()
        self.creds = None
        if os.path.exists(G_TOKEN):
            try:
                with open(G_TOKEN, encoding="utf-8") as f:
                    granted = json.load(f).get("scopes") or []
                if G_SCOPES[0] in granted:
                    self.creds = Credentials.from_authorized_user_file(G_TOKEN, G_SCOPES)
            except Exception:
                self.creds = None

    def connected(self):
        return self.creds is not None

    def _save(self):
        with open(G_TOKEN, "w", encoding="utf-8") as f:
            f.write(self.creds.to_json())
        _restrict(G_TOKEN)

    def login(self):
        secret = google_secret_path()
        if not secret:
            raise RuntimeError("Falta o arquivo do Google. Use o botao JSON do Google na tela inicial.")
        flow = InstalledAppFlow.from_client_secrets_file(secret, G_SCOPES)
        self.creds = flow.run_local_server(port=0)
        self._save()

    def logout(self):
        # Revoga os tokens no Google e apaga o arquivo local: o proximo login
        # abre o navegador e pede consentimento de novo.
        if self.creds is not None:
            for tok in (getattr(self.creds, "refresh_token", None), getattr(self.creds, "token", None)):
                if tok:
                    try:
                        requests.post("https://oauth2.googleapis.com/revoke", data={"token": tok}, timeout=30)
                    except Exception:
                        pass
        self.creds = None
        # apaga tambem a copia legada ao lado do .py (mesmo motivo do logout Microsoft)
        for f in (G_TOKEN, os.path.join(BASE, "google_token.json")):
            try:
                if os.path.exists(f):
                    os.remove(f)
            except Exception:
                pass

    def headers(self, force=False):
        with self.lock:
            if self.creds is None:
                raise Fatal("Entre no Google Drive primeiro.")
            if force or not self.creds.valid:
                try:
                    self.creds.refresh(GRequest())
                except Exception as e:
                    raise Fatal("A sessão do Google expirou. Clique em 'Entrar no Google Drive' de novo. (%s)" % e)
                self._save()
            return {"Authorization": "Bearer " + self.creds.token}

    def req(self, method, url, tries=7, **kw):
        extra = kw.pop("headers", {})
        for i in range(tries):
            try:
                r = requests.request(method, url, headers={**self.headers(), **extra},
                                     timeout=120, **kw)
            except requests.RequestException:
                time.sleep(min(60, 2 ** i))
                continue
            if r.status_code == 401:
                self.headers(force=True)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(120, 2 ** i))
                continue
            if r.status_code == 403:
                try:
                    reason = r.json()["error"]["errors"][0]["reason"]
                except Exception:
                    reason = ""
                if reason in ("storageQuotaExceeded", "dailyLimitExceeded"):
                    raise Fatal("Limite do Google atingido (%s). Seu Drive pode estar cheio ou o "
                                "limite diario de envio acabou. Libere espaco ou continue amanha." % reason)
                if reason in ("rateLimitExceeded", "userRateLimitExceeded"):
                    time.sleep(min(120, 5 * 2 ** i))
                    continue
            return r
        raise RuntimeError("Google nao respondeu: " + url)


# ---------------- Motor de migracao ----------------
class Engine:
    def __init__(self, log):
        self.log = log
        self.db = DB()
        self.ms = None
        self.g = G()
        self.local_root = None
        self.dest_id = None
        self.stop = threading.Event()
        self.running = False
        self.slock = threading.Lock()
        self.flock = threading.Lock()
        self.bytes_done = 0
        self.total_bytes = 0
        self.total_files = 0
        self.files_done = 0
        self.files_err = 0
        self.active = {}
        self.samples = []
        self.status_text = ""
        self.fcache = {r[0]: r[1] for r in self.db.q("SELECT path,gid FROM folders")}

    # ----- listar pastas raiz -----
    def root_folders(self):
        out = []
        if self.local_root:
            for e in sorted(os.scandir(self.local_root), key=lambda x: x.name.lower()):
                if e.is_dir() and not e.name.startswith('.'):
                    out.append((e.name, e.name, 0))
            return out
        url = GRAPH + "/me/drive/root/children"
        params = {"$top": 200, "$select": "id,name,size,folder,file"}
        while url:
            r = self.ms.get(url, params=params)
            params = None
            if not r.ok:
                raise RuntimeError("Erro ao listar OneDrive: %s %s" % (r.status_code, r.text[:200]))
            j = r.json()
            for it in j.get("value", []):
                if "folder" in it:
                    out.append((it["id"], it["name"], it.get("size", 0)))
            url = j.get("@odata.nextLink")
        out.sort(key=lambda x: x[1].lower())
        return out

    # ----- varredura -----
    def scan(self, selected, dest_name, rescan):
        done_scans = set(json.loads((self.db.q("SELECT v FROM meta WHERE k='scanned'") or [("[]",)])[0][0]))
        for od_id, name in selected:
            if self.stop.is_set():
                raise Stopped()
            key = name
            if key in done_scans and not rescan:
                continue
            self.status_text = "Lendo pasta: " + name
            self.log("Lendo a pasta '%s' no OneDrive..." % name)
            if self.local_root:
                n = self._scan_local(name)
            else:
              n = self._scan_tree(od_id, "" if name == ROOT_FILES else name,
                                root_only=(name == ROOT_FILES), root_id=od_id)
            self.log("  %d itens encontrados em '%s'." % (n, name))
            done_scans.add(key)
            self.db.q("INSERT OR REPLACE INTO meta VALUES('scanned',?)", (json.dumps(sorted(done_scans)),), commit=True)

    def _scan_local(self, name):
        count = 0
        skip = ("desktop.ini", "thumbs.db")
        if name == ROOT_FILES:
            base = self.local_root
            rows = []
            for e in os.scandir(base):
                if e.is_file() and e.name.lower() not in skip:
                    rows.append((e.name, "file", e.stat().st_size, e.path, "pending", None, datetime.fromtimestamp(e.stat().st_mtime).astimezone().isoformat()))
            self.db.many(ITEM_UPSERT, rows)
            return len(rows)
        base = os.path.join(self.local_root, name)
        rows = [(name, "dir", 0, base, "pending", None, None)]
        for dp, dns, fns in os.walk(base):
            if self.stop.is_set():
                raise Stopped()
            rel = os.path.relpath(dp, self.local_root).replace("\\", "/")
            for d in dns:
                rows.append((rel + "/" + d, "dir", 0, os.path.join(dp, d), "pending", None, None))
            for fn in fns:
                if fn.lower() in skip:
                    continue
                fp = os.path.join(dp, fn)
                try:
                    sz = os.stat(fp).st_size
                except OSError:
                    continue
                rows.append((rel + "/" + fn, "file", sz, fp, "pending", None, datetime.fromtimestamp(os.stat(fp).st_mtime).astimezone().isoformat()))
            if len(rows) > 2000:
                self.db.many(ITEM_UPSERT, rows)
                count += len(rows)
                rows = []
                self.status_text = "Lendo pastas... %d itens" % count
        self.db.many(ITEM_UPSERT, rows)
        return count + len(rows)

    def _scan_tree(self, top_id, top_path, root_only=False, root_id=None):
        count = 0
        stack = [(top_id, top_path)]
        if top_path:
            self.db.q(ITEM_UPSERT, (top_path, "dir", 0, top_id, "pending", None, None), commit=True)
        while stack:
            if self.stop.is_set():
                raise Stopped()
            fid, fpath = stack.pop()
            if root_only:
                url = GRAPH + "/me/drive/root/children"
            else:
                url = GRAPH + "/me/drive/items/%s/children" % fid
            params = {"$top": 200, "$select": "id,name,size,folder,file,package,fileSystemInfo,lastModifiedDateTime"}
            rows = []
            while url:
                r = self.ms.get(url, params=params)
                params = None
                if not r.ok:
                    raise RuntimeError("Erro ao ler '%s': %s %s" % (fpath, r.status_code, r.text[:200]))
                j = r.json()
                for it in j.get("value", []):
                    p = (fpath + "/" + it["name"]) if fpath else it["name"]
                    if "folder" in it:
                        if root_only:
                            continue
                        rows.append((p, "dir", 0, it["id"], "pending", None, None))
                        stack.append((it["id"], p))
                    elif "package" in it:
                        rows.append((p, "file", it.get("size", 0), it["id"], "skipped",
                                     "Item especial (ex: OneNote), nao copiado", None))
                    else:
                        mt = (it.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or it.get("lastModifiedDateTime")
                        rows.append((p, "file", it.get("size", 0), it["id"], "pending", None, mt))
                url = j.get("@odata.nextLink")
            self.db.many(ITEM_UPSERT, rows)
            count += len(rows)
            self.status_text = "Lendo pastas... %d itens (%s)" % (count, fpath[-40:])
            if root_only:
                break
        return count

    # ----- pastas no Google -----
    def ensure_folder(self, relpath, dest_name):
        if relpath in self.fcache:
            return self.fcache[relpath]
        with self.flock:
            return self._ensure(relpath, dest_name)

    def _ensure(self, relpath, dest_name):
        if relpath in self.fcache:
            return self.fcache[relpath]
        if relpath == "" and self.dest_id:
            self.fcache[""] = self.dest_id
            return self.dest_id
        if relpath == "":
            parent, name = "root", dest_name
        else:
            head, _, tail = relpath.rpartition("/")
            parent, name = self._ensure(head, dest_name), tail
        q = "name='%s' and mimeType='%s' and '%s' in parents and trashed=false" % (esc(name), FOLDER_MIME, parent)
        r = self.g.req("GET", G_FILES, params={"q": q, "fields": "files(id)", "spaces": "drive"})
        gid = None
        if r.ok and r.json().get("files"):
            gid = r.json()["files"][0]["id"]
        else:
            r = self.g.req("POST", G_FILES, params={"fields": "id"},
                           json={"name": name, "mimeType": FOLDER_MIME, "parents": [parent]})
            if not r.ok:
                raise RuntimeError("Nao consegui criar pasta '%s': %s" % (name, r.text[:200]))
            gid = r.json()["id"]
        self.fcache[relpath] = gid
        self.db.q("INSERT OR REPLACE INTO folders VALUES(?,?)", (relpath, gid), commit=True)
        return gid

    # ----- download em pedacos -----
    def fresh_url(self, od_id):
        r = self.ms.get(GRAPH + "/me/drive/items/" + od_id)
        if not r.ok:
            raise RuntimeError("Nao consegui o link do arquivo: %s" % r.status_code)
        u = r.json().get("@microsoft.graph.downloadUrl")
        if not u:
            raise RuntimeError("Arquivo sem link de download")
        return u

    def fetch(self, od_id, holder, offset, n):
        if self.local_root:
            for i in range(5):
                if self.stop.is_set():
                    raise Stopped()
                try:
                    with open(od_id, "rb") as f:
                        f.seek(offset)
                        b = f.read(n)
                    if len(b) >= n:
                        return b
                except OSError:
                    pass
                time.sleep(min(30, 2 ** i))
            raise RuntimeError("Nao consegui ler o arquivo local (esta baixando do OneDrive?)")
        for i in range(7):
            if self.stop.is_set():
                raise Stopped()
            if not holder.get("url"):
                holder["url"] = self.fresh_url(od_id)
            try:
                r = requests.get(holder["url"], stream=True, timeout=120,
                                 headers={"Range": "bytes=%d-%d" % (offset, offset + n - 1)})
            except requests.RequestException:
                time.sleep(min(60, 2 ** i))
                continue
            if r.status_code in (200, 206) and not (r.status_code == 200 and offset > 0):
                buf = bytearray()
                try:
                    for c in r.iter_content(1 << 20):
                        buf += c
                        if len(buf) >= n:
                            break
                except requests.RequestException:
                    pass
                finally:
                    r.close()
                if len(buf) >= n:
                    return bytes(buf[:n])
                time.sleep(min(60, 2 ** i))
                continue
            r.close()
            if r.status_code in (401, 403, 404, 410, 200):
                holder["url"] = None
            time.sleep(min(60, 2 ** i))
        raise RuntimeError("Falha ao baixar do OneDrive")

    # ----- upload de um arquivo -----
    def add_bytes(self, d):
        with self.slock:
            self.bytes_done += d

    def transfer(self, row, dest_name):
        rid, path, size, od_id, mtime = row
        head, _, name = path.rpartition("/")
        parent = self.ensure_folder(head, dest_name)
        meta = {"name": name, "parents": [parent]}
        if mtime:
            meta["modifiedTime"] = mtime
        # ja existe com o mesmo nome?
        q = "name='%s' and '%s' in parents and trashed=false" % (esc(name), parent)
        r = self.g.req("GET", G_FILES, params={"q": q, "fields": "files(id,size)"})
        if r.ok:
            existing = r.json().get("files", [])
            for f in existing:
                if int(f.get("size", -1)) == size:
                    self.add_bytes(size)
                    return
            if existing:
                # nome ocupado com outro tamanho: salva como "arquivo (2).ext", "arquivo (3).ext"...
                stem, dot, ext = name.rpartition(".")
                for i in range(2, 100):
                    cand = "%s (%d)%s%s" % (stem, i, dot, ext) if dot and stem else "%s (%d)" % (name, i)
                    cq = "name='%s' and '%s' in parents and trashed=false" % (esc(cand), parent)
                    cr = self.g.req("GET", G_FILES, params={"q": cq, "fields": "files(id,size)"})
                    found = cr.json().get("files", []) if cr.ok else []
                    if not found:
                        self.log("Nome ja existe no destino; salvando como: " + cand)
                        name = cand
                        meta["name"] = cand
                        break
                    if int(found[0].get("size", -1)) == size:
                        self.add_bytes(size)
                        return
        if size == 0:
            r = self.g.req("POST", G_FILES, params={"fields": "id"}, json=meta)
            if not r.ok:
                raise RuntimeError("Erro ao criar arquivo vazio: %s" % r.text[:150])
            return
        counted = 0
        for attempt in range(3):
            try:
                counted = self._upload(rid, name, parent, size, od_id, path, meta)
                return
            except Restart:
                self.log("Reiniciando o envio de: " + path)
        raise RuntimeError("Falhou apos 3 tentativas")

    def _upload(self, rid, name, parent, size, od_id, path, meta=None):
        r = self.g.req("POST", G_UPLOAD, params={"uploadType": "resumable", "fields": "id,size"},
                       json=meta or {"name": name, "parents": [parent]},
                       headers={"X-Upload-Content-Length": str(size)})
        if not r.ok or "Location" not in r.headers:
            raise RuntimeError("Google recusou iniciar envio: %s %s" % (r.status_code, r.text[:150]))
        sess = r.headers["Location"]
        self.active[rid] = (path, 0, size)
        holder = {}
        offset = 0
        counted = 0
        attempt = 0
        result = None
        try:
            while offset < size:
                if self.stop.is_set():
                    raise Stopped()
                n = min(CHUNK, size - offset)
                data = self.fetch(od_id, holder, offset, n)
                end = offset + n - 1
                code, resp = None, None
                try:
                    resp = requests.put(sess, data=data, timeout=300, allow_redirects=False, headers={
                        "Content-Length": str(n), "Content-Range": "bytes %d-%d/%d" % (offset, end, size)})
                    code = resp.status_code
                except requests.RequestException:
                    pass
                if code in (200, 201):
                    result = resp.json()
                    offset = size
                elif code == 308:
                    rng = resp.headers.get("Range")
                    offset = int(rng.split("-")[1]) + 1 if rng else 0
                    attempt = 0
                else:
                    if code in (404, 410):
                        raise Restart()
                    attempt += 1
                    if attempt > 8:
                        raise RuntimeError("Envio falhou (codigo %s)" % code)
                    time.sleep(min(60, 2 ** attempt))
                    try:
                        st = requests.put(sess, timeout=60, allow_redirects=False, headers={
                            "Content-Length": "0", "Content-Range": "bytes */%d" % size})
                        if st.status_code in (200, 201):
                            result = st.json()
                            offset = size
                        elif st.status_code == 308:
                            rng = st.headers.get("Range")
                            offset = int(rng.split("-")[1]) + 1 if rng else 0
                        elif st.status_code in (404, 410):
                            raise Restart()
                    except requests.RequestException:
                        pass
                self.add_bytes(offset - counted)
                counted = offset
                self.active[rid] = (path, counted, size)
            if result is None or int(result.get("size", -1)) != size:
                raise RuntimeError("Tamanho no destino nao confere")
        except (Stopped, Restart):
            self.add_bytes(-counted)
            raise
        except Exception:
            self.add_bytes(-counted)
            raise
        finally:
            self.active.pop(rid, None)
        return counted

    # ----- worker -----
    def worker(self, q, dest_name):
        while not self.stop.is_set():
            try:
                row = q.get_nowait()
            except queue.Empty:
                return
            ph = False
            if self.local_root:
                try:
                    a = os.stat(row[3]).st_file_attributes if IS_WIN else 0
                    ph = IS_WIN and bool(a & (0x400000 | 0x40000 | 0x1000))
                except OSError:
                    pass
            try:
                self.transfer(row, dest_name)
                if ph and IS_WIN:
                    try:
                        subprocess.run(["attrib", "+U", "-P", row[3]], capture_output=True, timeout=60)
                    except Exception:
                        pass
                self.db.q("UPDATE items SET status='done',msg=NULL WHERE id=?", (row[0],), commit=True)
                with self.slock:
                    self.files_done += 1
            except Stopped:
                return
            except Fatal as e:
                self.log("PARADO: %s" % e)
                self.stop.set()
                return
            except Exception as e:
                self.db.q("UPDATE items SET status='error',msg=? WHERE id=?", (str(e)[:300], row[0]), commit=True)
                with self.slock:
                    self.files_err += 1
                self.log("ERRO em %s: %s" % (row[1], e))

    # ----- job -----
    def run(self, selected, dest_name, rescan, threads):
        self.running = True
        self.stop.clear()
        keep_awake(True)  # nao deixar o PC dormir
        try:
            self.scan(selected, dest_name, rescan)
            self.status_text = "Criando pastas no Google Drive..."
            dirs = self.db.q("SELECT path FROM items WHERE kind='dir' AND status='pending' ORDER BY path")
            self.ensure_folder("", dest_name)
            from concurrent.futures import ThreadPoolExecutor
            todo = [p for (p,) in dirs if p not in self.fcache]
            levels = {}
            for p in todo:
                levels.setdefault(p.count("/"), []).append(p)
            made = 0
            self.log("Criando %d pastas no Google Drive (8 por vez)..." % len(todo))

            def mk(p):
                if self.stop.is_set():
                    raise Stopped()
                self._ensure(p, dest_name)

            with ThreadPoolExecutor(8) as ex:
                for lv in sorted(levels):
                    for _ in ex.map(mk, levels[lv]):
                        made += 1
                        if made % 25 == 0:
                            self.status_text = "Criando pastas no Google Drive... %d de %d" % (made, len(todo))
            self.db.q("UPDATE items SET status='done' WHERE kind='dir'", commit=True)
            tot = self.db.q("SELECT COUNT(*),COALESCE(SUM(size),0) FROM items WHERE kind='file' AND status IN ('pending','done','error')")[0]
            done = self.db.q("SELECT COUNT(*),COALESCE(SUM(size),0) FROM items WHERE kind='file' AND status='done'")[0]
            self.total_files, self.total_bytes = tot
            self.files_done, self.bytes_done = done
            self.files_err = 0
            pend = self.db.q("SELECT id,path,size,od_id,mtime FROM items WHERE kind='file' AND status='pending' ORDER BY id")
            self.log("Pronto para enviar %d arquivos (%s). Já concluídos antes: %d." %
                     (len(pend), fmt_gb(sum(p[2] for p in pend)), self.files_done))
            self.status_text = "Enviando..."
            q = queue.Queue()
            for p in pend:
                q.put(p)
            ts = [threading.Thread(target=self.worker, args=(q, dest_name), daemon=True) for _ in range(threads)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            if self.stop.is_set():
                self.log("Pausado. Clique em Iniciar para continuar de onde parou.")
            else:
                self.log("Concluido! %d arquivos enviados, %d com erro." % (self.files_done, self.files_err))
                self.write_report()
        except Stopped:
            self.log("Pausado.")
        except Fatal as e:
            self.log("PARADO: %s" % e)
        except Exception as e:
            self.log("ERRO: %s" % e)
        finally:
            self.running = False
            self.status_text = "Parado"
            keep_awake(False)

    def write_report(self):
        rows = self.db.q("SELECT path,size,status,msg FROM items WHERE kind='file' AND status IN ('error','skipped') ORDER BY path")
        with open(REPORT, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["Caminho", "Tamanho (bytes)", "Situacao", "Motivo"])
            w.writerows(rows)
        if rows:
            self.log("Relatorio de falhas/ignorados: " + REPORT)

    def retry_errors(self):
        self.db.q("UPDATE items SET status='pending',msg=NULL WHERE status='error'", commit=True)


# ---------------- Interface ----------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("Migrador OneDrive -> Google Drive")
        root.geometry("860x700")
        self.cfg = load_cfg()
        if int(self.cfg.get("scope_version", 0) or 0) < 2:
            # escopo drive.file: pasta de destino do escopo completo nao e acessivel; recriar pelo nome
            self.cfg.pop("dest_id", None)
            self.cfg.pop("dest_name", None)
            self.cfg["scope_version"] = 2
            save_cfg(self.cfg)
        self.logq = queue.Queue()
        self.engine = Engine(self.logq.put)
        self.folders = []
        self.build()
        self.init_ms()
        self.refresh_accounts()
        self.check_saved()
        self.tick()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    def build(self):
        r = self.root
        r.configure(bg="#e8ecf3")
        r.geometry("1120x720")
        r.minsize(920, 600)
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure(".", background="#e8ecf3", font=("TkDefaultFont", 10))
        st.configure("TLabel", background="#e8ecf3")
        st.configure("Card.TLabelframe", background="#ffffff", relief="solid", borderwidth=1, bordercolor="#cbd5e1")
        st.configure("Card.TLabelframe.Label", background="#ffffff", font=("TkDefaultFont", 10, "bold"))
        st.configure("TButton", padding=7)
        st.configure("Accent.TButton", background="#2563eb", foreground="#ffffff", padding=8, font=("TkDefaultFont", 10, "bold"))
        st.map("Accent.TButton", background=[("active", "#1d4ed8"), ("disabled", "#93a5c4")])
        st.configure("Danger.TButton", background="#dc2626", foreground="#ffffff", padding=8, font=("TkDefaultFont", 10, "bold"))
        st.map("Danger.TButton", background=[("active", "#b91c1c")])
        st.configure("Ghost.TButton", background="#e2e8f0", foreground="#1e293b", padding=6)
        st.map("Ghost.TButton", background=[("active", "#cbd5e1")])
        st.configure("Title.TLabel", background="#111827", foreground="#ffffff", font=("TkDefaultFont", 16, "bold"))
        st.configure("Sub.TLabel", background="#111827", foreground="#cbd5e1", font=("TkDefaultFont", 10))

        hdr = tk.Frame(r, bg="#111827")
        hdr.pack(fill="x")
        ttk.Label(hdr, text="MigradorDrive", style="Title.TLabel").pack(side="left", padx=16, pady=(10, 0))
        ttk.Label(hdr, text="OneDrive pessoal / pasta local  →  Google Drive (sem ocupar disco)", style="Sub.TLabel").pack(side="left", padx=12, pady=(14, 0))

        # ---- contas (Entrar vira Desconectar quando conectado) ----
        f1 = ttk.LabelFrame(r, text="Contas", style="Card.TLabelframe")
        f1.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(f1, text="OneDrive pessoal", font=("TkDefaultFont", 10, "bold")).grid(row=0, column=0, sticky="w", padx=10, pady=8)
        self.lb_ms = ttk.Label(f1, text="")
        self.lb_ms.grid(row=0, column=1, sticky="w", padx=6)
        self.btn_ms = ttk.Button(f1, text="Entrar no OneDrive", style="Accent.TButton", command=self.toggle_ms)
        self.btn_ms.grid(row=0, column=2, padx=6, pady=8)
        ttk.Label(f1, text="Google Drive", font=("TkDefaultFont", 10, "bold")).grid(row=1, column=0, sticky="w", padx=10, pady=(0, 8))
        self.lb_g = ttk.Label(f1, text="")
        self.lb_g.grid(row=1, column=1, sticky="w", padx=6)
        self.btn_g = ttk.Button(f1, text="Entrar no Google Drive", style="Accent.TButton", command=self.toggle_g)
        self.btn_g.grid(row=1, column=2, padx=6, pady=(0, 8))
        ttk.Button(f1, text="JSON do Google... (guia)", style="Ghost.TButton", command=self.google_json).grid(row=0, column=3, rowspan=2, padx=10)

        # ---- meio: pastas a esquerda, destino/progresso a direita ----
        mid = ttk.PanedWindow(r, orient="horizontal")
        mid.pack(fill="both", expand=True, padx=10, pady=4)

        left = ttk.LabelFrame(mid, text="1 · O que migrar", style="Card.TLabelframe")
        mid.add(left, weight=2)
        org = ttk.Frame(left)
        org.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(org, text="Origem:").pack(side="left")
        self.use_local = tk.BooleanVar(value=False)
        ttk.Radiobutton(org, text="OneDrive", variable=self.use_local, value=False, command=self.toggle_origin).pack(side="left", padx=4)
        ttk.Radiobutton(org, text="Pasta local", variable=self.use_local, value=True, command=self.toggle_origin).pack(side="left")
        top = ttk.Frame(left)
        top.pack(fill="x", padx=8, pady=2)
        ttk.Button(top, text="Carregar pastas da origem", style="Ghost.TButton", command=self.load_folders).pack(side="left")
        ttk.Button(top, text="Marcar tudo", style="Ghost.TButton", command=lambda: self.lst.select_set(0, "end")).pack(side="left", padx=6)
        self.lb_local = ttk.Label(left, text="", wraplength=420, justify="left")
        self.lb_local.pack(fill="x", padx=8)
        self.lst = tk.Listbox(left, selectmode="extended", height=10, exportselection=False,
                              bg="#ffffff", fg="#1e293b", selectbackground="#2563eb", selectforeground="#ffffff", relief="solid", borderwidth=1, highlightthickness=0)
        self.lst.pack(fill="both", expand=True, padx=8, pady=4)
        self.rescan = tk.BooleanVar(value=False)
        ttk.Checkbutton(left, text="Reler as pastas da origem (achar arquivos novos/alterados)", variable=self.rescan).pack(anchor="w", padx=8, pady=(0, 8))
        if self.cfg.get("selected"):
            self.lst.insert("end", "Continuar com as %d pastas da ultima vez (ou clique em Carregar pastas para mudar)" % len(self.cfg["selected"]))

        right = ttk.LabelFrame(mid, text="2 · Destino e progresso", style="Card.TLabelframe")
        mid.add(right, weight=3)
        ttk.Label(right, text="Pasta de destino no Google Drive (criada pelo app):").pack(anchor="w", padx=10, pady=(8, 2))
        dr = ttk.Frame(right)
        dr.pack(fill="x", padx=10)
        self.dest = tk.StringVar(value=self.cfg.get("dest", "Migrado do OneDrive"))
        ttk.Entry(dr, textvariable=self.dest).pack(side="left", fill="x", expand=True)
        self.lb_dest = ttk.Label(dr, text="", foreground="#047857")
        self.lb_dest.pack(side="left", padx=6)
        thr = ttk.Frame(right)
        thr.pack(fill="x", padx=10, pady=(6, 2))
        ttk.Label(thr, text="Envios ao mesmo tempo:").pack(side="left")
        self.threads = tk.IntVar(value=int(self.cfg.get("threads", 3)))
        ttk.Spinbox(thr, from_=1, to=8, textvariable=self.threads, width=3).pack(side="left", padx=6)
        self.engine.dest_id = self.cfg.get("dest_id")
        if self.engine.dest_id:
            self.lb_dest.config(text="Destino: " + self.cfg.get("dest_name", "?"))
        self.pb = ttk.Progressbar(right, maximum=1000)
        self.pb.pack(fill="x", padx=10, pady=(8, 4))
        self.lb_stat = ttk.Label(right, text="Parado", font=("TkDefaultFont", 11, "bold"))
        self.lb_stat.pack(anchor="w", padx=10)
        self.lb_files = ttk.Label(right, text="")
        self.lb_files.pack(anchor="w", padx=10)
        self.lb_cur = ttk.Label(right, text="", foreground="#64748b", wraplength=640, justify="left")
        self.lb_cur.pack(anchor="w", padx=10, pady=(2, 4))
        ttk.Label(right, text="Registro").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(right, height=8, state="disabled", bg="#0f172a", fg="#e2e8f0", insertbackground="#e2e8f0", relief="flat", highlightthickness=0)
        self.log.pack(fill="both", expand=True, padx=10, pady=(2, 10))

        # ---- rodape: secundarios a esquerda, acoes a direita ----
        foot = tk.Frame(r, bg="#e8ecf3")
        foot.pack(fill="x", padx=10, pady=(2, 10))
        ttk.Button(foot, text="Tentar de novo os que falharam", style="Ghost.TButton", command=self.retry).pack(side="left")
        ttk.Button(foot, text="Abrir relatorio de falhas", style="Ghost.TButton", command=self.open_report).pack(side="left", padx=6)
        ttk.Button(foot, text="Abrir log", style="Ghost.TButton", command=lambda: open_file(LOG_FILE)).pack(side="left")
        self.btn_start = ttk.Button(foot, text="Iniciar / Continuar", style="Accent.TButton", command=self.start)
        self.btn_start.pack(side="right")
        self.btn_stop = ttk.Button(foot, text="Pausar", style="Ghost.TButton", command=self.pause)
        self.btn_stop.pack(side="right", padx=6)

    # --- contas ---
    def init_ms(self):
        cid = self.cfg.get("ms_client_id") or DEFAULT_MS_CLIENT_ID
        self.engine.ms = MS(cid)

    def refresh_accounts(self):
        ms = self.engine.ms
        ms_on = bool(ms and ms.connected())
        g_on = self.engine.g.connected()
        self.lb_ms.config(text="● conectado" if ms_on else "○ não conectado", foreground="#047857" if ms_on else "#64748b")
        self.lb_g.config(text="● conectado" if g_on else "○ não conectado", foreground="#047857" if g_on else "#64748b")
        self.btn_ms.config(text="Desconectar do OneDrive" if ms_on else "Entrar no OneDrive",
                           style="Danger.TButton" if ms_on else "Accent.TButton")
        self.btn_g.config(text="Desconectar do Google Drive" if g_on else "Entrar no Google Drive",
                          style="Danger.TButton" if g_on else "Accent.TButton")

    def check_saved(self):
        def run():
            ms = self.engine.ms
            if ms and ms.connected():
                try:
                    ms.token()
                    self.logq.put("OneDrive: login salvo carregado.")
                except Exception as e:
                    self.logq.put("OneDrive: login salvo expirou, entre de novo. (%s)" % e)
            elif ms:
                self.logq.put("OneDrive: ainda sem login.")
            g = self.engine.g
            if g.connected():
                try:
                    g.headers()
                    self.logq.put("Google Drive: login salvo carregado.")
                except Exception as e:
                    self.logq.put("Google Drive: login salvo expirou, entre de novo. (%s)" % e)
                    g.creds = None
            elif os.path.exists(G_TOKEN):
                self.logq.put("Google Drive: login salvo e antigo/incompativel, entre de novo.")
            self.root.after(0, self.refresh_accounts)
        threading.Thread(target=run, daemon=True).start()

    def google_json(self):
        """Janela do JSON do Google: estado atual + passo a passo (inclui modo Teste/testadores)."""
        w = tk.Toplevel(self.root)
        w.title("JSON do Google (client_secret)")
        w.geometry("660x580")
        w.minsize(560, 420)
        w.grab_set()
        cur = google_secret_path()
        fonte = "nenhum arquivo encontrado"
        if cur == G_SECRET_BUNDLED:
            fonte = "embutido no programa (app do mantenedor)"
        elif cur:
            fonte = "seu arquivo, importado por voce"
        lbl = ttk.Label(w, text="JSON atual: %s" % fonte, font=("TkDefaultFont", 10, "bold"))
        lbl.pack(anchor="w", padx=10, pady=(10, 2))
        ttk.Label(w, text="O ID do aplicativo Microsoft ja vem fixo no programa — voce nao precisa configurar nada da Microsoft alem de entrar na conta.").pack(anchor="w", padx=10)

        guia = (
            "COMO CONSEGUIR O SEU JSON (uma vez so)\n"
            "Se voce for usar o JSON embutido do mantenedor, pode pular isto —\n"
            "mas o mantenedor precisa adicionar o SEU e-mail como testador (passo 4).\n\n"
            "1) Abra https://console.cloud.google.com e crie um projeto novo (ex.: Migrador).\n"
            "2) APIs e servicos > Biblioteca > ative a \"Google Drive API\".\n"
            "3) APIs e servicos > Tela de permissao OAuth:\n"
            "   - Publico: Externo; preencha nome do app e e-mails de suporte/contato.\n"
            "   - NAO e preciso publicar o app nem ter dominio proprio para entrar com\n"
            "     uma conta Google pessoal comum: em modo Teste, quem autoriza o login\n"
            "     sao apenas os e-mails listados como testadores (passo 4). Publicar\n"
            "     exigiria verificacao do Google (inclui dominio) — evite.\n"
            "4) Na mesma tela, secao \"Publico-alvo\" (Audience) > \"Test users\" >\n"
            "   adicione o e-mail da conta Google que vai usar o programa neste PC.\n"
            "   Somente esses e-mails conseguem autorizar; qualquer outro recebe erro.\n"
            "   ATENCAO: em modo Teste, o login do Google expira em 7 dias. Quando\n"
            "   expirar, e so clicar em \"Entrar no Google Drive\" de novo e reaprovar.\n"
            "5) Credenciais > Criar credenciais > ID do cliente OAuth >\n"
            "   Tipo: \"App para computador\" > Criar > Baixar JSON.\n"
            "6) Volte aqui e clique em \"Escolher meu JSON...\".\n\n"
            "Na tela de login do Google pode aparecer \"app nao verificado\":\n"
            "clique em Avancado > Acessar Migrador. Isso e normal em modo Teste.\n"
        )
        txt = scrolledtext.ScrolledText(w, height=18, wrap="word", bg="#ffffff", fg="#1e293b", relief="solid", borderwidth=1)
        txt.pack(fill="both", expand=True, padx=10, pady=6)
        txt.insert("1.0", guia)
        txt.config(state="disabled")

        def pick():
            p = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
            if not p:
                return
            try:
                info = json.load(open(p, encoding="utf-8"))
                cid = (info.get("installed") or info.get("web") or {}).get("client_id", "?")
            except Exception as e:
                return messagebox.showerror("JSON invalido", "Nao consegui ler esse arquivo: %s" % e)
            shutil.copyfile(p, G_SECRET_USER)
            _restrict(G_SECRET_USER)
            lbl.config(text="JSON atual: seu arquivo, importado por voce (client_id ...%s)" % str(cid)[-6:])
            self.logq.put("JSON do Google importado (client_id ...%s)." % str(cid)[-6:])
            self.refresh_accounts()

        def remover():
            if os.path.exists(G_SECRET_USER):
                os.remove(G_SECRET_USER)
                lbl.config(text="JSON atual: %s" % ("embutido no programa (app do mantenedor)" if google_secret_path() == G_SECRET_BUNDLED else "nenhum arquivo encontrado"))
                self.logq.put("Seu JSON do Google foi removido.")

        botoes = ttk.Frame(w)
        botoes.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(botoes, text="Escolher meu JSON...", style="Accent.TButton", command=pick).pack(side="left")
        ttk.Button(botoes, text="Remover meu JSON", style="Ghost.TButton", command=remover).pack(side="left", padx=6)
        ttk.Button(botoes, text="Fechar", style="Ghost.TButton", command=w.destroy).pack(side="right")

    def bg(self, fn, done=None):
        def run():
            try:
                res = fn()
                self.root.after(0, lambda: done(res) if done else None)
            except Exception as e:
                self.logq.put("ERRO: %s" % e)
            self.root.after(0, self.refresh_accounts)
        threading.Thread(target=run, daemon=True).start()

    def toggle_ms(self):
        if self.engine.ms and self.engine.ms.connected():
            if messagebox.askyesno("Desconectar", "Desconectar do OneDrive? O acesso salvo sera apagado e revogado; para conectar de novo voce vai aprovar tudo no navegador outra vez.", parent=self.root):
                self.engine.ms.logout()
                self.logq.put("OneDrive desconectado (acesso apagado/revogado).")
                self.refresh_accounts()
        else:
            self.login_ms()

    def toggle_g(self):
        if self.engine.g.connected():
            if messagebox.askyesno("Desconectar", "Desconectar do Google Drive? O acesso salvo sera apagado e revogado; para conectar de novo voce vai aprovar tudo no navegador outra vez.", parent=self.root):
                self.engine.g.logout()
                self.logq.put("Google Drive desconectado (acesso apagado/revogado).")
                self.refresh_accounts()
        else:
            self.login_g()

    def login_ms(self):
        if not self.engine.ms:
            return messagebox.showinfo("Falta configurar", "O aplicativo Microsoft nao esta disponivel neste build.")
        self.logq.put("Abrindo o login da Microsoft no navegador...")
        self.bg(lambda: self.engine.ms.login(self.logq.put), lambda _: self.logq.put("OneDrive conectado."))

    def login_g(self):
        if not google_secret_path():
            return messagebox.showinfo("Falta configurar", "Clique em 'JSON do Google...' e escolha o arquivo JSON do Google (tem o passo a passo la).")
        self.logq.put("Abrindo o login do Google no navegador...")
        self.bg(self.engine.g.login, lambda _: self.logq.put("Google Drive conectado."))

    def toggle_origin(self):
        if self.use_local.get():
            p = filedialog.askdirectory(title="Escolha a pasta local de origem")
            if not p:
                self.use_local.set(False)
                return
            self.engine.local_root = p
            self.lb_local.config(text=p)
            self.logq.put("Origem local: %s" % p)
        else:
            self.engine.local_root = None
            self.lb_local.config(text="")
        self.folders = []
        self.lst.delete(0, "end")

    # --- pastas ---
    def load_folders(self):
        if not self.engine.local_root and (not self.engine.ms or not self.engine.ms.connected()):
            return messagebox.showinfo("Atencao", "Entre no OneDrive primeiro.")

        def done(res):
            self.folders = [(rid, ROOT_FILES) for rid in ["root"]] + [(i, n) for i, n, s in res]
            sizes = {n: s for i, n, s in res}
            self.lst.delete(0, "end")
            self.lst.insert("end", ROOT_FILES)
            for i, n, s in res:
                self.lst.insert("end", "%s   (%s)" % (n, fmt_gb(s)))
            self.lst.select_set(0, "end")
            self.logq.put("%d pastas encontradas na raiz do OneDrive." % len(res))
        self.bg(self.engine.root_folders, done)

    # --- controle ---
    def start(self):
        e = self.engine
        if e.running:
            return
        if self.folders:
            sel = [self.folders[i] for i in self.lst.curselection()]
            if not sel:
                return messagebox.showinfo("Atencao", "Escolha ao menos uma pasta.")
            self.cfg["selected"] = [list(x) for x in sel]
        elif self.cfg.get("selected"):
            sel = [tuple(x) for x in self.cfg["selected"]]
            self.logq.put("Continuando com as %d pastas escolhidas da ultima vez." % len(sel))
        else:
            return messagebox.showinfo("Atencao", "Clique em 'Carregar pastas do OneDrive' e escolha o que migrar.")
        if not e.g.connected() or (not e.local_root and (not e.ms or not e.ms.connected())):
            return messagebox.showinfo("Atencao", "Entre no Google Drive" + ("" if e.local_root else " e no OneDrive") + " primeiro.")
        self.cfg["dest"] = self.dest.get().strip() or "Migrado do OneDrive"
        self.cfg["threads"] = max(1, min(8, int(self.threads.get())))
        save_cfg(self.cfg)
        threading.Thread(target=e.run, args=(sel, self.cfg["dest"], self.rescan.get(), self.cfg["threads"]),
                         daemon=True).start()

    def pause(self):
        self.engine.stop.set()
        self.logq.put("Pausando... aguarde os envios em andamento terminarem o pedaco atual.")

    def retry(self):
        self.engine.retry_errors()
        self.logq.put("Arquivos com erro voltaram para a fila. Clique em Iniciar.")

    def open_report(self):
        self.engine.write_report()
        if os.path.exists(REPORT):
            open_file(REPORT)

    def on_close(self):
        if self.engine.running and not messagebox.askyesno("Sair", "A migracao esta rodando. Sair mesmo? (continua de onde parou depois)"):
            return
        self.engine.stop.set()
        self.root.destroy()

    # --- atualizacao da tela ---
    def tick(self):
        while True:
            try:
                m = self.logq.get_nowait()
            except queue.Empty:
                break
            line = time.strftime("%H:%M:%S ") + m
            try:
                with open(LOG_FILE, "a", encoding="utf-8") as lf:
                    lf.write(line + "\n")
            except Exception:
                pass
            self.log.config(state="normal")
            self.log.insert("end", line + "\n")
            self.log.see("end")
            self.log.config(state="disabled")
        e = self.engine
        now = time.time()
        e.samples.append((now, e.bytes_done))
        e.samples = [s for s in e.samples if now - s[0] <= 30]
        speed = 0
        if len(e.samples) > 1 and e.samples[-1][0] > e.samples[0][0]:
            speed = max(0, (e.samples[-1][1] - e.samples[0][1]) / (e.samples[-1][0] - e.samples[0][0]))
        if e.running:
            self.lb_stat.config(text=e.status_text)
        else:
            self.lb_stat.config(text="Parado")
        if e.total_bytes:
            self.pb["value"] = min(1000, 1000 * e.bytes_done / e.total_bytes)
            rest = e.total_bytes - e.bytes_done
            eta = ""
            if speed > 0 and e.running:
                s = int(rest / speed)
                eta = "  |  faltam ~%dh%02dmin" % (s // 3600, (s % 3600) // 60)
            self.lb_files.config(text="%d de %d arquivos  |  %s de %s  |  %.1f MB/s%s  |  erros: %d" % (
                e.files_done, e.total_files, fmt_gb(e.bytes_done), fmt_gb(e.total_bytes), speed / 1048576, eta, e.files_err))
        act = list(e.active.values())
        head = "Envios ativos agora: %d\n" % len(act) if e.running else ""
        self.lb_cur.config(text=head + "\n".join("%s  (%d%%)" % (p[-80:], 100 * c // max(1, s)) for p, c, s in act[:8]))
        self.root.after(1000, self.tick)


if __name__ == "__main__":
    try:
        root = tk.Tk()
    except tk.TclError as e:
        print("Nao foi possivel abrir a janela (%s)." % e)
        print("No Linux, rode dentro do ambiente grafico (nao por SSH puro).")
        sys.exit(1)
    App(root)
    root.mainloop()
