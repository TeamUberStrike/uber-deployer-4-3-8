import os
import re
import subprocess
import sys

DEFAULT_WEB_CONFIG = r"C:\code\uber-server-4-3-8\Artifacts\UberStrike.Channels.Portal\Web.config"
ARTIFACTS_PATH = r"C:\code\uber-server-4-3-8\Artifacts"
HOSTNAME = "uberstrike.com"

CSS_KEYS = {
    "CommonChannel": "https://uberstrike.com/CommonChannel/",
    "ImagesRoot": "https://uberstrike.com/CommonChannel/Content/images/",
    "CommonVideoRoot": "https://uberstrike.com/CommonChannel/Content/videos/",
}


def fix_css_paths(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        content = f.read()

    changed = False
    for key, value in CSS_KEYS.items():
        pattern = r'(<add key="' + key + r'" value=")[^"]*(")'
        replacement = r"\g<1>" + value + r"\g<2>"
        new_content, n = re.subn(pattern, replacement, content)
        if n:
            content = new_content
            changed = True

    if changed:
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(content)
        print("CSS paths fixed in", path)
    else:
        print("CSS paths already correct in", path)

    return changed


def main():
    config_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_WEB_CONFIG
    config_path = os.path.abspath(config_path)
    fix_css_paths(config_path)

    here = os.path.dirname(os.path.abspath(__file__))
    cmd = [
        "poetry", "run", "python", "deploy.py",
        "--path", ARTIFACTS_PATH,
        "portal",
        "--webservice-hostname", HOSTNAME,
    ]
    print("running:", " ".join(cmd))
    subprocess.run(cmd, cwd=here, check=True)


if __name__ == "__main__":
    main()
