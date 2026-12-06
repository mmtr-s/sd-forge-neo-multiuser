def preload(parser):
    parser.add_argument("--multiuser-admins", type=str, default="", help="comma separated user names (from --gradio-auth) that get administrator rights")
    parser.add_argument("--multiuser-dir", type=str, default=None, help="directory for per-user files (default: <data-dir>/user_data)")
    parser.add_argument("--multiuser-shared-settings", type=str, default="", help="comma separated setting keys that stay common to all users (only admins can change them)")
