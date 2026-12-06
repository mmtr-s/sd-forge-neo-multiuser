from modules import script_callbacks

from mu_forge_lib import core

script_callbacks.on_before_ui(core.before_ui)
script_callbacks.on_app_started(core.app_started)
