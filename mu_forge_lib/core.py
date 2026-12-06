"""Per-user settings for Forge Neo.

The WebUI is a single process with global state. Instead of building one UI per user,
a context variable records who sent the current request, and the global objects
(opts, styles, ui-config, params.txt, cmd_opts) resolve to that user's data.
"""

import builtins
import contextvars
import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time

import gradio as gr
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from modules import shared
from modules.paths_internal import data_path, default_output_dir, script_path
from modules.shared_cmd_options import cmd_opts
from modules.util import truncate_path

LOG = "[multiuser]"

# Settings that act on the whole server, or are only applied while the UI is built.
SHARED_SETTINGS = {
    "temp_dir", "gradio_theme", "gradio_themes_cache", "setting_allocated_vram", "localization",
    "quicksettings_list", "quicksettings_accordion", "quicksettings_accordion_starts_closed",
    "ui_tab_order", "hidden_tabs", "ui_reorder_list",
    "disabled_extensions", "disable_all_extensions", "restore_config_state_file",
}
ADMIN_ONLY_ELEM_IDS = {"settings_restart_gradio", "sett_unload_sd_model", "settings_reload_script_bodies", "calculate_all_checkpoint_hash"}
ADMIN_ONLY_CONTAINERS = {"tab_extensions"}

# output folder settings -> folder name inside output/<user>
OUTPUT_DIRS = {
    "outdir_txt2img_samples": "txt2img-images",
    "outdir_img2img_samples": "img2img-images",
    "outdir_extras_samples": "extras-images",
    "outdir_videos": "videos",
    "outdir_txt2img_grids": "txt2img-grids",
    "outdir_img2img_grids": "img2img-grids",
    "outdir_save": "images",
    "outdir_init_images": "init-images",
}
# these override the settings above when not empty
OUTPUT_OVERRIDES = ("outdir_samples", "outdir_grids", "outdir_hires_samples")

_current: contextvars.ContextVar = contextvars.ContextVar("multiuser_current", default=None)
_users: dict = {}
_lock = threading.RLock()
_env_lock = threading.Lock()
BOOT_ID = secrets.token_hex(8)  # changes whenever the WebUI process is restarted
QT_VARIABLES = ("QT_QPA_PLATFORM_PLUGIN_PATH", "QT_QPA_FONTDIR")
_base_styles = None


def enabled() -> bool:
    return bool(cmd_opts.gradio_auth or cmd_opts.gradio_auth_path)


def current():
    return _current.get()


def admin_names() -> set:
    return {x.strip() for x in cmd_opts.multiuser_admins.split(",") if x.strip()}


def users_root() -> str:
    return os.path.abspath(cmd_opts.multiuser_dir or os.path.join(data_path, "user_data"))


def outputs_root() -> str:
    """The standard output folder. Each user gets a folder with their name in it."""
    return os.path.abspath(default_output_dir)


def folder_name(username: str) -> str:
    """Safe folder name that does not collide, also on case-insensitive file systems"""
    reserved = re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", username)
    if re.fullmatch(r"[a-z0-9_\-][a-z0-9_.\-]{0,63}", username) and not username.endswith(".") and not reserved:
        return username
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", username)[:32]
    return f"{safe}~{hashlib.sha256(username.encode('utf8')).hexdigest()[:8]}"


def base_data() -> dict:
    return shared.opts.__dict__["data"]


def common_value(key: str):
    """The common value of a setting. base data only holds values that differ from the default."""
    base = base_data()
    if key in base:
        return base[key]
    info = shared.opts.data_labels.get(key)
    return info.default if info is not None else None


def shared_keys() -> set:
    extra = {x.strip() for x in cmd_opts.multiuser_shared_settings.split(",") if x.strip()}
    system = {k for k, v in shared.opts.data_labels.items() if v.category_id == "system"}
    return SHARED_SETTINGS | system | extra


class User:
    def __init__(self, name: str):
        from modules.styles import StyleDatabase

        self.name = name
        self.dir = os.path.join(users_root(), folder_name(name))
        os.makedirs(self.dir, exist_ok=True)

        self.config_file = self.path("config.json")
        self.ui_config_file = self.path("ui-config.json")
        self.params_file = self.path("params.txt")
        self.css_file = self.path("user.css")

        self.outputs_dir = os.path.join(outputs_root(), folder_name(name))
        self.old_outputs_dir = self.path("outputs")  # used by an earlier version

        # first login: start from a copy of the common files
        is_new = not os.path.exists(self.config_file)
        if is_new:
            write_json(self.config_file, base_data())
        if not os.path.exists(self.ui_config_file):
            if os.path.exists(cmd_opts.ui_config_file):
                shutil.copy(cmd_opts.ui_config_file, self.ui_config_file)
            else:
                write_json(self.ui_config_file, {})
        seed(os.path.join(data_path, "user.css"), self.css_file)

        style_files = []
        for filename in ("styles.csv", "styles_integrated.csv"):
            target = self.path(filename)
            source = next((str(p) for p in _base_styles.all_styles_files if os.path.basename(p) == filename), None)
            if source:
                seed(source, target)
            style_files.append(target)
        self.styles = StyleDatabase(style_files)

        if not os.path.isdir(self.outputs_dir):
            self.setup_outputs(is_new)

        self.data = dict(base_data())
        try:
            with open(self.config_file, "r", encoding="utf8") as file:
                self.data.update(json.load(file))
        except Exception as e:
            print(f"{LOG} could not read {self.config_file}, using common settings: {e}")

    def setup_outputs(self, is_new: bool):
        """Creates output/<user> and points the output settings of config.json to it"""
        try:
            with open(self.config_file, "r", encoding="utf8") as file:
                data = json.load(file)
        except Exception as e:
            print(f"{LOG} could not read {self.config_file}, output folders not changed: {e}")
            return

        values = {key: truncate_path(os.path.join(self.outputs_dir, name)) for key, name in OUTPUT_DIRS.items()}
        values.update({key: "" for key in OUTPUT_OVERRIDES})

        for key, value in values.items():
            # keep the paths that were edited by hand; replace the common ones and those of an earlier version
            old = truncate_path(os.path.join(self.old_outputs_dir, OUTPUT_DIRS.get(key, "")))
            if is_new or data.get(key, common_value(key)) in (common_value(key), old):
                data[key] = value

        write_json(self.config_file, data)
        os.makedirs(self.outputs_dir, exist_ok=True)

    def path(self, filename: str) -> str:
        return os.path.join(self.dir, filename)

    @property
    def admin(self) -> bool:
        return self.name in admin_names()

    def sync_shared(self):
        base = base_data()
        keys = shared_keys()
        for key, value in list(base.items()):
            if key in keys or key not in self.data:
                self.data[key] = value


def seed(source: str, target: str):
    if os.path.exists(source) and not os.path.exists(target):
        shutil.copy(source, target)


def write_json(filename: str, data: dict):
    with open(filename, "w", encoding="utf8") as file:
        json.dump(data, file, indent=4, ensure_ascii=False)


def get_user(name: str) -> User:
    with _lock:
        if name not in _users:
            _users[name] = User(name)
        user = _users[name]
    user.sync_shared()
    return user


class activate:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        user = get_user(self.name) if self.name else None
        self.token = _current.set(user)
        return user

    def __exit__(self, *exc):
        _current.reset(self.token)


# ---------------------------------------------------------------- config.json


def patch_options():
    from modules.options import Options

    def get_data(self):
        user = current()
        if user is not None and self is shared.opts:
            return user.data
        return self.__dict__.get("data")

    def set_data(self, value):
        self.__dict__["data"] = value

    original_setattr = Options.__setattr__
    original_save = Options.save

    def setattr_(self, key, value):
        user = current()
        if user is None or key not in self.data_labels:
            return original_setattr(self, key, value)

        common = key in shared_keys()
        # Neo's restricted_opts does not list every output folder setting
        restricted = key in self.restricted_opts or key in OUTPUT_DIRS or key in OUTPUT_OVERRIDES
        if not user.admin and (common or restricted):
            raise RuntimeError(f"only administrators can change '{key}'")

        original_setattr(self, key, value)
        if common and key in user.data:
            base_data()[key] = user.data[key]

    def save(self, filename):
        user = current()
        if user is None or os.path.abspath(filename) != os.path.abspath(shared.config_filename):
            return original_save(self, filename)

        assert not cmd_opts.freeze_settings, "saving settings is disabled"
        with _lock:
            write_json(user.config_file, user.data)
            if user.admin:
                write_json(filename, base_data())

    Options.data = property(get_data, set_data)
    Options.__setattr__ = setattr_
    Options.save = save


# ---------------------------------------------------------------- styles


class StylesProxy:
    """Stands in for shared.prompt_styles and forwards to the current user's database"""

    def __init__(self, base):
        self.__dict__["base"] = base

    def _db(self):
        user = current()
        return user.styles if user is not None else self.base

    def __getattr__(self, name):
        return getattr(self._db(), name)

    def __setattr__(self, name, value):
        setattr(self._db(), name, value)

    # buttons keep a reference to this method from the time the UI is built
    def reload(self):
        return self._db().reload()


def patch_styles():
    global _base_styles
    if not isinstance(shared.prompt_styles, StylesProxy):
        _base_styles = shared.prompt_styles
        shared.prompt_styles = StylesProxy(_base_styles)


# ---------------------------------------------------------------- ui-config.json / params.txt


def patch_loadsave():
    from modules.ui_loadsave import UiLoadsave

    original_add_component = UiLoadsave.add_component

    def get_filename(self):
        user = current()
        return user.ui_config_file if user is not None else self.__dict__["filename"]

    def set_filename(self, value):
        self.__dict__["filename"] = value

    def add_component(self, path, x):
        self.__dict__.setdefault("mu_components", []).append((path, x))
        return original_add_component(self, path, x)

    UiLoadsave.filename = property(get_filename, set_filename)
    UiLoadsave.add_component = add_component


def user_open(file, *args, **kwargs):
    user = current()
    if user is not None and isinstance(file, str) and os.path.abspath(file) == os.path.abspath(os.path.join(data_path, "params.txt")):
        file = user.params_file
    return builtins.open(file, *args, **kwargs)


def patch_params():
    from modules import infotext_utils, processing

    # module globals take precedence over builtins, so only these two modules are affected
    processing.open = user_open
    infotext_utils.open = user_open


# ---------------------------------------------------------------- output folders


def patch_open_folder():
    from modules import util

    original_open_folder = util.open_folder

    def open_folder(path):
        # the button falls back to the common folder that was set when the UI was built
        user = current()
        if user is not None:
            for key in OUTPUT_DIRS:
                common = common_value(key)
                if common and user.data.get(key) and os.path.abspath(common) == os.path.abspath(path):
                    path = user.data[key]
                    break

        # Importing opencv points these variables to its own Qt. A Qt file manager started
        # by xdg-open inherits them and fails ("Could not load the Qt platform plugin xcb").
        # Only values that point into opencv are removed, for this one launch.
        if not sys.platform.startswith(("win", "darwin")):
            with _env_lock:
                saved = {k: os.environ.pop(k) for k in QT_VARIABLES if "cv2" in os.environ.get(k, "")}
                try:
                    return original_open_folder(path)
                finally:
                    os.environ.update(saved)
        return original_open_folder(path)

    util.open_folder = open_folder


def is_inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(os.path.join(folder, ""))


def may_download(path: str, username) -> bool:
    """user_data is never served. In output/, administrators may read everything and
    other users only their own folder."""
    if not username:
        return False

    admin = username in admin_names()
    own = os.path.join(outputs_root(), folder_name(username))

    # check both the path as written and with links resolved
    for resolve in (os.path.abspath, os.path.realpath):
        normalize = lambda x: os.path.normcase(resolve(x))
        target = normalize(path)
        if is_inside(target, normalize(users_root())):
            return False
        if not admin and is_inside(target, normalize(outputs_root())) and not is_inside(target, normalize(own)):
            return False

    return True


def guard_file_routes(app) -> bool:
    def guard(inner):
        async def guarded(scope, receive, send):
            request = Request(scope)
            for path in scope.get("path_params", {}).values():
                if not may_download(path, request_username(request)):
                    return await Response("File not allowed", status_code=403)(scope, receive, send)
            return await inner(scope, receive, send)

        return guarded

    found = set()
    for route in app.router.routes:
        path = getattr(route, "path", "")
        if path.startswith(("/file=", "/file/")):
            route.app = guard(route.app)
            found.add(path[:6])

    return found >= {"/file=", "/file/"}


# ---------------------------------------------------------------- --administrator


def patch_cmd_opts():
    base_class = type(cmd_opts)

    def flag(name, for_user):
        def getter(self):
            user = current()
            return for_user(user) if user is not None else self.__dict__[name]

        def setter(self, value):
            self.__dict__[name] = value

        return property(getter, setter)

    cmd_opts.__class__ = type(
        "MultiUserNamespace",
        (base_class,),
        {
            "administrator": flag("administrator", lambda user: user.admin),
            "disable_extension_access": flag("disable_extension_access", lambda user: not user.admin),
        },
    )


def admin_only_ids(blocks) -> set:
    cached = getattr(blocks, "mu_admin_ids", None)
    if cached is not None:
        return cached

    ids = set()

    def add_tree(block):
        ids.add(block._id)
        for child in getattr(block, "children", None) or []:
            add_tree(child)

    for block in list(blocks.blocks.values()):
        if block.elem_id in ADMIN_ONLY_CONTAINERS:
            add_tree(block)
        elif block.elem_id in ADMIN_ONLY_ELEM_IDS:
            ids.add(block._id)

    blocks.mu_admin_ids = ids
    return ids


def patch_gradio_events():
    original_process_api = gr.Blocks.process_api

    async def process_api(self, *args, **kwargs):
        request = kwargs.get("request")
        if isinstance(request, list):
            request = request[0] if request else None
        name = getattr(request, "username", None)

        with activate(name) as user:
            if user is not None and not user.admin:
                block_fn = kwargs.get("block_fn", args[0] if args else None)
                if isinstance(block_fn, int):
                    block_fn = self.fns[block_fn]
                protected = admin_only_ids(self)
                # "load" events only read data
                if any(target in protected and event != "load" for target, event in block_fn.targets):
                    raise gr.Error("この操作には管理者権限が必要です / Administrator rights required")

            return await original_process_api(self, *args, **kwargs)

    gr.Blocks.process_api = process_api


# ---------------------------------------------------------------- generation thread


def sync_model_selection():
    """The loaded model is global: select the current user's model before running a job"""
    from modules import sd_models
    from modules_forge import main_entry

    checkpoint_info = sd_models.select_checkpoint()
    if checkpoint_info is None:
        return

    dtype, _ = main_entry.forge_unet_storage_dtype_options.get(shared.opts.forge_unet_storage_dtype, (None, False))
    wanted = dict(checkpoint_info=checkpoint_info, additional_modules=shared.opts.forge_additional_modules, unet_storage_dtype=dtype)

    if str(wanted) != str(sd_models.model_data.forge_loading_parameters):
        main_entry.refresh_model_loading_parameters()


def patch_main_thread():
    from modules_forge import main_thread

    original_init = main_thread.Task.__init__
    original_work = main_thread.Task.work

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.mu_context = contextvars.copy_context()

    def work(self):
        def run():
            if current() is not None:
                try:
                    sync_model_selection()
                except Exception as e:
                    print(f"{LOG} could not select the model for {current().name}: {e}")
            original_work(self)

        self.mu_context.run(run)

    main_thread.Task.__init__ = init
    main_thread.Task.work = work


# ---------------------------------------------------------------- page load


def request_username(request):
    app = request.app
    if getattr(app, "auth_dependency", None) is not None:
        return app.auth_dependency(request)
    token = request.cookies.get(f"access-token-{app.cookie_id}") or request.cookies.get(f"access-token-unsecure-{app.cookie_id}")
    return app.tokens.get(token)


def user_page_config(config: dict, user: User) -> dict:
    """Rewrites the initial values of the page for this user. Called with the user active."""
    from modules.ui_components import InputAccordionImpl
    from modules_forge import main_entry

    config = copy.deepcopy(config)
    props = {c["id"]: c.setdefault("props", {}) for c in config["components"]}

    def put(block, name, value):
        if block is not None and block._id in props:
            props[block._id][name] = value

    demo = shared.demo
    loadsave = demo.ui_loadsave

    try:
        with open(user.ui_config_file, "r", encoding="utf8") as file:
            mine = json.load(file)
    except Exception as e:
        print(f"{LOG} could not read {user.ui_config_file}: {e}")
        mine = {}

    for path, x in getattr(loadsave, "mu_components", []):
        for field in ("visible", "value", "minimum", "maximum", "step", "selected"):
            key = f"{path}/{field}"
            if getattr(x, "custom_script_source", None) is not None:
                key = f"customscript/{x.custom_script_source}/{key}"
            if key not in mine or mine[key] == loadsave.ui_settings.get(key):
                continue

            value = mine[key]
            choices = props.get(x._id, {}).get("choices")
            if field == "value" and choices and isinstance(x, (gr.Dropdown, gr.Radio)):
                allowed = [c[1] if isinstance(c, (list, tuple)) else c for c in choices]
                if any(v not in allowed for v in (value if isinstance(value, list) else [value])):
                    continue

            if isinstance(x, InputAccordionImpl):
                if field == "visible":
                    put(x.accordion, "visible", value)
                    continue
                if field == "value":
                    put(x.accordion, "open", value)
            put(x, field, value)

    put(main_entry.ui_forge_preset, "value", shared.opts.forge_preset)

    style_names = [(name, name) for name in shared.prompt_styles.styles]
    for block in demo.blocks.values():
        if re.fullmatch(r"(txt2img|img2img)_styles(_edit_select)?", block.elem_id or ""):
            put(block, "choices", style_names)

    return config


def patch_page():
    from modules import ui_gradio_extensions

    original_response = shared.GradioTemplateResponseOriginal

    def template_response(*args, **kwargs):
        context = args[1] if len(args) > 1 else None
        if isinstance(context, dict) and "components" in context.get("config", {}):
            name = request_username(context["request"])
            if name:
                with activate(name) as user:
                    try:
                        context = {**context, "config": user_page_config(context["config"], user)}
                        args = (args[0], context, *args[2:])
                    except Exception as e:
                        print(f"{LOG} could not prepare the page for {name}: {e!r}")
        return original_response(*args, **kwargs)

    shared.GradioTemplateResponseOriginal = template_response

    original_css_html = ui_gradio_extensions.css_html

    def css_html():
        # replace the common user.css with a per-user one at the same position
        head = original_css_html()
        head = re.sub(r'<link rel="stylesheet" property="stylesheet" href="file=[^"]*[/\\]user\.css\?[^"]*">', "", head)
        return head + '<link rel="stylesheet" property="stylesheet" href="./multiuser/user.css">' + '<script type="text/javascript" src="./multiuser/logout.js"></script>'

    ui_gradio_extensions.css_html = css_html


def user_css(request: Request):
    name = request_username(request)
    css = ""
    if name:
        user = get_user(name)
        if os.path.exists(user.css_file):
            with open(user.css_file, "r", encoding="utf-8-sig", errors="replace") as file:
                css = file.read()
        if not user.admin:
            hidden = [f"#{x}" for x in sorted(ADMIN_ONLY_ELEM_IDS | ADMIN_ONLY_CONTAINERS)]
            hidden += [f"#{x}-button" for x in sorted(ADMIN_ONLY_CONTAINERS)]
            css += "\n" + ", ".join(hidden) + " { display: none !important; }\n"
    return Response(css, media_type="text/css", headers={"Cache-Control": "no-store"})


LOGOUT_JS = r"""
(function () {
    // "Logout" at the right end of the tab bar. It restarts the whole WebUI (frees VRAM/RAM,
    // e.g. after an out-of-memory) and so logs out every user. Every logged in user can use it.
    const ID = "mu_logout";
    const BOOT = "__BOOT__";
    let busy = false;

    const CONFIRM = "WebUIを再起動し、ログイン中の全ユーザーをログアウトします。\n実行中の生成はすべて中断されます。よろしいですか？\n\nRestart the WebUI and log out all users?";

    function showOverlay(text) {
        const box = document.createElement("div");
        box.id = "mu_overlay";
        box.textContent = text;
        box.style.cssText = "position:fixed;inset:0;z-index:99999;display:flex;align-items:center;justify-content:center;" +
            "background:rgba(0,0,0,.75);color:#fff;font-size:20px;text-align:center;padding:24px";
        document.body.appendChild(box);
        return box;
    }

    async function bootState() {
        // "same": same process, "new": restarted or logged out, "down": no answer
        try {
            const r = await fetch("./multiuser/boot", { cache: "no-store" });
            if (r.status === 401) return "new";
            if (r.ok) return (await r.json()).id === BOOT ? "same" : "new";
        } catch (e) { /* server is down */ }
        return "down";
    }

    async function restart() {
        busy = true;
        const box = showOverlay("WebUIを再起動しています… / Restarting the WebUI…");
        try {
            const r = await fetch("./multiuser/restart", { method: "POST", headers: { "X-Multiuser-Restart": "1" } });
            if (!r.ok) {
                const d = await r.json().catch(() => ({}));
                throw new Error(d.message || ("HTTP " + r.status));
            }
        } catch (e) {
            box.remove();
            busy = false;
            alert("再起動できませんでした / Could not restart:\n" + e.message);
            return;
        }
        const wait = async () => {
            if ((await bootState()) === "new") { window.location.href = "./"; return; }
            setTimeout(wait, 2000);
        };
        setTimeout(wait, 3000);
    }

    function ensure() {
        const nav = document.querySelector("#tabs > .tab-nav");
        if (!nav || nav.querySelector("#" + ID)) return;

        const tab = [...nav.querySelectorAll("button")].find(b => !b.classList.contains("selected"));
        const button = document.createElement("button");
        button.id = ID;
        button.type = "button";
        button.className = tab ? tab.className : "";
        button.textContent = "Logout";
        button.title = "Restart the WebUI and log out all users";
        button.style.marginLeft = "auto";
        button.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();
            if (busy || !confirm(CONFIRM)) return;
            restart();
        });
        nav.appendChild(button);
    }

    // gradio can rebuild the tab bar, so keep checking
    new MutationObserver(ensure).observe(document.documentElement, { childList: true, subtree: true });
    ensure();

    // when somebody restarts the WebUI, every other open page goes back to the login screen.
    // Only for a page that showed the WebUI itself (never the login screen: it would erase what is typed).
    setInterval(async function () {
        if (busy || !document.querySelector("#" + ID)) return;
        if ((await bootState()) === "new" && !document.querySelector("input[type=password]")) window.location.reload();
    }, 5000);
})();
"""


def logout_js(request: Request):
    # the login screen loads this script too: it must do nothing there
    if not request_username(request):
        return Response("// not logged in\n", media_type="application/javascript", headers={"Cache-Control": "no-store"})
    code = LOGOUT_JS.replace("__BOOT__", BOOT_ID)
    return Response(code, media_type="application/javascript", headers={"Cache-Control": "no-store"})


def boot_id(request: Request):
    if not request_username(request):
        return JSONResponse({"message": "login required"}, status_code=401, headers={"Cache-Control": "no-store"})
    return JSONResponse({"id": BOOT_ID}, headers={"Cache-Control": "no-store"})


def restart_webui(request: Request):
    """Restarts the whole WebUI process. Any logged in user; a custom header keeps other sites from calling it."""
    from modules import restart

    if request.headers.get("X-Multiuser-Restart") != "1":
        return JSONResponse({"message": "bad request"}, status_code=403)

    name = request_username(request)
    if not name:
        return JSONResponse({"message": "login required"}, status_code=401)

    use_launcher = restart.is_restartable()
    if not use_launcher and sys.platform.startswith("win"):
        return JSONResponse({"message": "start the WebUI with webui.bat to enable restarting"}, status_code=501)

    def run():
        time.sleep(1.0)  # let the answer reach the browser
        print(f"{LOG} restarting the WebUI (requested by {name})", flush=True)
        if use_launcher:
            restart.restart_program()  # webui.sh / webui.bat start it again
        else:
            sys.stdout.flush()
            sys.stderr.flush()
            # started with "python launch.py": replace this process by a new one with the same arguments
            os.environ["SD_WEBUI_RESTARTING"] = "1"  # do not open the browser again
            os.execv(sys.executable, [sys.executable, *sys.argv])

    threading.Thread(target=run, daemon=True).start()
    return JSONResponse({"ok": True})


# ----------------------------------------------------------------

_installed = False
_flag_cleared = False


def clear_restart_flag():
    """Like prepare_environment(): the file tmp/restart only asks the launcher for one restart.
    That function is skipped with --skip-prepare-environment, and a stale file would then restart
    the WebUI again every time it is stopped."""
    global _flag_cleared
    if _flag_cleared:
        return
    _flag_cleared = True
    try:
        os.remove(os.path.join(script_path, "tmp", "restart"))
        os.environ.setdefault("SD_WEBUI_RESTARTING", "1")
    except OSError:
        pass


def before_ui():
    global _installed
    if not enabled():
        return

    clear_restart_flag()
    patch_styles()
    if _installed:
        return

    patch_options()
    patch_loadsave()
    patch_params()
    patch_cmd_opts()
    patch_gradio_events()
    patch_main_thread()
    patch_open_folder()
    patch_page()
    _installed = True

    names = [name for name, *_ in credentials()]
    print(f"{LOG} enabled: {len(names)} user(s), administrators: {', '.join(sorted(admin_names())) or '(none)'}, files in {users_root()}")
    for unknown in sorted(admin_names() - set(names)):
        print(f"{LOG} WARNING: administrator '{unknown}' is not listed in --gradio-auth")


def credentials():
    from modules.initialize_util import get_gradio_auth_creds

    return get_gradio_auth_creds()


def app_started(demo, app):
    if not _installed or demo is None:
        return
    app.add_api_route("/multiuser/user.css", user_css, methods=["GET"])
    app.add_api_route("/multiuser/logout.js", logout_js, methods=["GET"])
    app.add_api_route("/multiuser/boot", boot_id, methods=["GET"])
    app.add_api_route("/multiuser/restart", restart_webui, methods=["POST"])
    # the data directory is served by gradio: keep users out of each other's images,
    # and out of the files that usually hold passwords or the common settings
    private = [users_root(), shared.config_filename, cmd_opts.gradio_auth_path]
    if not guard_file_routes(app):
        print(f"{LOG} WARNING: unknown gradio version, blocking all downloads from {outputs_root()}")
        private.append(outputs_root())
    private += [os.path.join(script_path, x) for x in ("webui-user.bat", "webui-user.sh")]
    demo.blocked_paths = list(demo.blocked_paths or []) + [os.path.abspath(x) for x in private if x]
