# sd-forge-neo-multiuser

Per-user settings, output folders and an in-UI restart button for
[Stable Diffusion WebUI Forge Classic Neo](https://github.com/Haoming02/sd-webui-forge-classic)
when it runs with `--gradio-auth`.

With plain `--gradio-auth user1:pass1,user2:pass2`, several people can log in, but they all share one
WebUI: the same `config.json`, styles, UI defaults, CSS, last-used parameters and output folder.
This extension gives every login its own copy of those files, its own output folder, and an
administrator / normal-user permission level.

## Features

- **Per-user files** – `config.json`, `ui-config.json`, `styles.csv`, `styles_integrated.csv`, `user.css`
  and `params.txt` are kept separately for each login.
- **Per-user output folder** – images go to `output/<user>/...`. Normal users can only fetch their own
  images through the browser; administrators can fetch everyone's.
- **Per-user administrator switch** – choose which logins are administrators with `--multiuser-admins`.
  Normal users cannot use the Extensions tab, Reload UI, output-folder settings and other server-wide
  settings.
- **Per-user model and UI preset** – each user's selected checkpoint, modules and UI preset are
  remembered; the matching model is loaded before each of that user's jobs.
- **Logout button that restarts the WebUI** – a `Logout` button at the right end of the tab bar restarts
  the whole WebUI process and logs everybody out. It is meant for recovering from an out-of-memory state
  that `Reload UI` cannot fix.

The extension does nothing when the WebUI is started without `--gradio-auth` / `--gradio-auth-path`.

## Requirements and tested environment

- Stable Diffusion WebUI Forge Classic Neo (the extension patches WebUI and Gradio internals).
- Tested with: Forge Classic Neo commit `69db0b8` (2026-12-05), Gradio 4.40.0, Python 3.13, Linux,
  CPU only (with dummy checkpoints, so the model switching was checked up to the point where the
  right model is selected for loading).
- **Not tested:** Windows, real image generation on a GPU, other Neo versions, other Gradio versions.

Because it replaces internal parts of the WebUI, an update of Neo may break it. Please open an issue
if it does.

## Installation

1. Install the extension:
   - In the WebUI: **Extensions → Install from URL**, enter
     `https://github.com/mmtr-s/sd-forge-neo-multiuser`, or
   - from a shell:
     ```
     cd <webui folder>/extensions
     git clone https://github.com/mmtr-s/sd-forge-neo-multiuser
     ```
2. Add `--gradio-auth` and `--multiuser-admins` to your command line (see below).
3. **Fully restart the WebUI.** *Reload UI* is not enough: the command-line options of this extension are
   registered when the program starts.

### Usage example

Windows, `webui-user.bat`:

```bat
set COMMANDLINE_ARGS=--gradio-auth alice:pass1,bob:pass2,carol:pass3 --multiuser-admins alice
```

Linux, `webui-user.sh`:

```sh
export COMMANDLINE_ARGS="--gradio-auth alice:pass1,bob:pass2,carol:pass3 --multiuser-admins alice"
```

Here `alice` is an administrator; `bob` and `carol` are normal users. You do not need `--administrator`.

On start-up the console shows a line like this:

```
[multiuser] enabled: 3 user(s), administrators: alice, files in .../user_data
```

If this line does not appear, nothing is separated and no permission is enforced.

## Command-line options

| Option | Meaning |
|---|---|
| `--multiuser-admins a,b` | Logins that are administrators. If omitted, everybody is a normal user. Names must match the user names in `--gradio-auth`. |
| `--multiuser-dir PATH` | Folder for the per-user files (default: `user_data/` in the data directory). |
| `--multiuser-shared-settings k1,k2` | Extra setting keys that stay common to all users (only administrators can change them). |

`--gradio-auth-path` works as well as `--gradio-auth`.

## Per-user files

On a user's first login, a folder `user_data/<user name>/` is created and filled with copies of the
common files. User names that contain upper-case letters or special characters get a short hash
appended to the folder name so that two names never share a folder, even on case-insensitive file
systems.

| File | When a manual edit takes effect |
|---|---|
| `config.json` | after a WebUI restart |
| `styles.csv`, `styles_integrated.csv` | after pressing the styles refresh button |
| `ui-config.json` | after reloading the page |
| `user.css` | after reloading the page |
| `params.txt` | immediately |

Notes:

- To change the starting values for **new** users, stop the WebUI and edit the common files in the WebUI
  folder before they log in for the first time.
- In Forge Neo, values managed by the UI preset (steps, size, sampler, ...) come from the user's
  `config.json`, not from `ui-config.json`.
- Settings in the shared categories (see "Limitations") that an administrator changes are also written
  to the common `config.json`.

## Output folders

A folder `output/<user name>/` is created, and the user's `config.json` is set to save there:

| Setting | Folder inside `output/<user name>/` |
|---|---|
| `outdir_txt2img_samples` | `txt2img-images` |
| `outdir_img2img_samples` | `img2img-images` |
| `outdir_extras_samples` | `extras-images` |
| `outdir_videos` | `videos` |
| `outdir_txt2img_grids` | `txt2img-grids` |
| `outdir_img2img_grids` | `img2img-grids` |
| `outdir_save` | `images` |
| `outdir_init_images` | `init-images` |

`outdir_samples`, `outdir_grids` and `outdir_hires_samples` override the settings above, so they are
cleared. If you start the WebUI with `--data-dir`, the `output/` folder inside it is used.

- If `output/<user name>/` does not exist yet (for example for a user created before this extension was
  installed), it is created on that user's next login. Only output settings that still hold the common
  default are rewritten; paths you changed by hand are kept. Images that already exist are never moved.
- After the folder exists, you can change a user's output paths in their `config.json`
  (effective after a restart).
- Through the browser (`/file=...`), a normal user can fetch images only from their own folder.
  Administrators can fetch images of every user under `output/`.
- Stock WebUI has no image gallery for browsing other users' folders. Administrators can use an
  image-browser extension that can open `output/`, or a file manager.

## Administrators and normal users

| Action | Administrator | Normal user |
|---|---|---|
| Use the Extensions tab (also when `--listen` is used) | yes | no |
| Reload UI, unload model, reload script bodies, calculate all checkpoint hashes | yes | no |
| Change output folders, file-name patterns and other restricted options | yes | no |
| Fetch other users' images | yes | no |
| Change server-wide settings (the *System* category, theme, tab layout, ...) | yes | no |
| Save own settings, styles and defaults | yes | yes |
| Use the Logout (restart) button | yes | yes |

Forge Classic Neo defines `--administrator`, but at the tested commit nothing reads it. This extension
therefore decides what "administrator" means. For other extensions, `cmd_opts.administrator` is switched
to match the user whose request is being handled.

## The Logout button (restarts the WebUI)

A `Logout` button appears at the right end of the tab bar for every logged-in user, administrator or not.
After a confirmation it **restarts the whole WebUI process and logs out all users**. A waiting screen is
shown, and the login screen appears when the WebUI is back.

Use it when generation stops working (for example after an out-of-memory error caused by an extension)
and *Reload UI* does not help. Normal users cannot use *Reload UI*, but they can use this button.

- Every running generation of every user is interrupted, and unsent prompts are lost. Press it with care.
- Other users' open pages return to the login screen by themselves within a few seconds.
  The login screen itself is never polled, so typing a password is not interrupted.
- It cannot be triggered by people who are not logged in, or by other websites.
- If the WebUI was started with `webui.sh` / `webui.bat`, it is restarted through Neo's own mechanism
  (`tmp/restart`).
- If it was started with `python launch.py`, on Linux the process is replaced by a new one with the same
  arguments. On Windows, the WebUI must be started with `webui.bat` for restarting to work (otherwise the
  button shows a message).
- The browser is not opened again after a restart.
- Neo only deletes `tmp/restart` in `prepare_environment()`, which `--skip-prepare-environment` skips.
  The extension deletes it at start-up, so a stale file cannot cause repeated restarts.

## The "Open image directory" buttons

These buttons open the folder on the computer that runs the WebUI, not on the computer of the person using
the browser. Each user's button opens that user's own output folder.

On Linux, importing OpenCV sets `QT_QPA_PLATFORM_PLUGIN_PATH` to OpenCV's own Qt. A Qt-based file manager
started through `xdg-open` inherits it and fails with
`Could not load the Qt platform plugin "xcb"`. The extension removes the variables that point into OpenCV
for that single launch.

## Limitations and security notes

- This extension separates settings and prevents mistakes. It is **not** a sandbox for untrusted users.
- The `--api` endpoints and URLs added by other extensions are neither separated nor restricted.
- The Checkpoint Merger, other extensions' features and folder-based batch processing are not restricted.
- The loaded model (VRAM), the generation queue, progress and interrupt are shared. Each job switches to the
  requesting user's checkpoint first, so users with different models cause a reload every time they take turns.
- Quick-settings layout, tab layout, theme, localization and other settings that are applied while the UI is
  built are common to all users.
- Passwords given in `--gradio-auth` are visible in the process list. Prefer `--gradio-auth-path` with a file
  outside the WebUI folder. The extension blocks browser access to `webui-user.bat` / `webui-user.sh`, the
  common `config.json`, the auth file and `user_data/`.
- Some messages shown in the browser (confirmation and error dialogs) are bilingual (Japanese / English).

## Uninstalling

Delete the extension folder and restart. The WebUI then uses the common files again. The `user_data/` and
`output/<user name>/` folders are left untouched.

## License

[GNU Affero General Public License v3.0](LICENSE), the same license as Forge Classic Neo.
