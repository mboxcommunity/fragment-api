"""Deploy the fragment-web Worker + custom domain via the CF API.

Token comes from the vault surrogate; it is passed to curl via a temp
config file (never on the command line, never printed).
"""
import base64
import json
import os
import subprocess
import sys

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry  # noqa: E402

ACCOUNT = "14fdcedecc6051d789579b7a0d6820c2"
SCRIPT = "fragment-web"
HOSTNAME = "fragment.mboxcommunity.org"
HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

token = dynamic_credential_entry("custom.cloudflare")["surrogate"]
cfg = os.path.join(HERE, ".cf-curlrc")
with open(cfg, "w") as f:
    f.write(f'header = "Authorization: Bearer {token}"\n')
os.chmod(cfg, 0o600)


def curl(args, data_files=None):
    cmd = ["curl", "-s", "-A", UA, "-K", cfg] + args
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return out.stdout


def main():
    src = open(os.path.join(HERE, "worker.js")).read()
    for name, token_ in (("index.html", "__INDEX_B64__"),
                         ("docs.html", "__DOCS_B64__"),
                         ("sdk.html", "__SDK_B64__"),
                         ("privacy.html", "__PRIVACY_B64__"),
                         ("terms.html", "__TERMS_B64__"),
                         ("stats.html", "__STATS_B64__")):
        raw = open(os.path.join(HERE, name), "rb").read()
        src = src.replace(token_, base64.b64encode(raw).decode())
    assert "__INDEX_B64__" not in src and "__DOCS_B64__" not in src \
        and "__SDK_B64__" not in src and "__PRIVACY_B64__" not in src \
        and "__TERMS_B64__" not in src and "__STATS_B64__" not in src

    meta = {"main_module": "worker.js", "compatibility_date": "2024-11-01"}
    os.makedirs("/tmp/fw", exist_ok=True)
    with open("/tmp/fw/metadata.json", "w") as f:
        json.dump(meta, f)
    with open("/tmp/fw/worker.js", "w") as f:
        f.write(src)
    out = curl([
        "-X", "PUT",
        f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
        f"/workers/scripts/{SCRIPT}",
        "-F", "metadata=@/tmp/fw/metadata.json;type=application/json",
        "-F", "worker.js=@/tmp/fw/worker.js;type=application/javascript+module",
    ])
    res = json.loads(out)
    print("script deploy:", res.get("success"), res.get("errors") or "")

    out = curl([
        "-X", "PUT",
        f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
        "/workers/domains",
        "-H", "Content-Type: application/json",
        "-d", json.dumps({"hostname": HOSTNAME, "service": SCRIPT,
                          "environment": "production"}),
    ])
    res = json.loads(out)
    print("domain attach:", res.get("success"), res.get("errors") or "",
          (res.get("result") or {}).get("hostname", ""))


if __name__ == "__main__":
    main()
