"""Deploy the fragment-api proxy Worker + custom domain via the CF API.
Usage: python3 deploy_api.py <tunnel-origin-url>
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry  # noqa: E402

ACCOUNT = "14fdcedecc6051d789579b7a0d6820c2"
SCRIPT = "fragment-api"
HOSTNAME = "fragment-api.mboxcommunity.org"
HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

origin = sys.argv[1].rstrip("/")
token = dynamic_credential_entry("custom.cloudflare")["surrogate"]
cfg = os.path.join(HERE, ".cf-curlrc")
with open(cfg, "w") as f:
    f.write(f'header = "Authorization: Bearer {token}"\n')
os.chmod(cfg, 0o600)


def curl(args):
    out = subprocess.run(["curl", "-s", "-A", UA, "-K", cfg] + args,
                         capture_output=True, text=True, timeout=120)
    return out.stdout


def main():
    src = open(os.path.join(HERE, "worker.js")).read().replace(
        "__ORIGIN__", origin)
    assert "__ORIGIN__" not in src
    os.makedirs("/tmp/fa", exist_ok=True)
    with open("/tmp/fa/metadata.json", "w") as f:
        json.dump({"main_module": "worker.js",
                   "compatibility_date": "2024-11-01"}, f)
    with open("/tmp/fa/worker.js", "w") as f:
        f.write(src)
    out = curl([
        "-X", "PUT",
        f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
        f"/workers/scripts/{SCRIPT}",
        "-F", "metadata=@/tmp/fa/metadata.json;type=application/json",
        "-F", "worker.js=@/tmp/fa/worker.js;type=application/javascript+module",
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

    # Audit #10: (re)set the ORIGIN_AUTH Worker secret on every deploy —
    # an API deploy can wipe script secrets. The value lives in a local
    # 600-perm file next to the repo root, never in source.
    secret_file = os.path.join(HERE, "..", ".origin_auth")
    if os.path.exists(secret_file):
        value = open(secret_file).read().strip()
        out = curl([
            "-X", "PUT",
            f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
            f"/workers/scripts/{SCRIPT}/secrets",
            "-H", "Content-Type: application/json",
            "-d", json.dumps({"name": "ORIGIN_AUTH", "text": value,
                              "type": "secret_text"}),
        ])
        res = json.loads(out)
        print("origin-auth secret:", res.get("success"),
              res.get("errors") or "")


if __name__ == "__main__":
    main()
