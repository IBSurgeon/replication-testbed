"""The first password of a new RCM: the host name and "password2027".

A new RCM without a users file and without initial-admin.json (a manual
install) makes its default user with the password <host name>password2027:
the name of the host, cut at the first dot, in lower case. The user must
change it: until then RCM refuses every request but the password change,
from the browser and over Digest (the CLI) alike. The login page shows the
host name, not the password. The CLI has no default password, and
"hqbirdrcm passwd" sets the new one.

The test does not touch the RCM of the stand. On the RCM host it starts a
second RCM from the same binary, in a temporary folder and on loopback
ports (module 92-ident first-password), runs the checks and removes it.
An RCM older than this rule has no "passwd" command: the test is SKIP then.

The path of fbagent --cluster-init (the same rule, made by the agent) needs a
host with no RCM yet; it is checked when a stand is made without
secrets.rcm_password.
"""
from tblib.cluster import TbError
from tblib.results import Results

HELP = "RCM: the first password is <host name>password2027, must be changed, Digest is held back until then"


def add_args(p):
    p.add_argument("--port", type=int, default=17444,
                   help="operator port of the temporary RCM on loopback (the port below it is its ingest port)")
    p.add_argument("--rcm-dir", default="",
                   help="folder with the hqbirdrcm binary to check (default: the RCM folder of the stand)")


def run(cl, a):
    res = Results("firstpassword", vars(a).copy())
    if not cl.cfg.rcm_enabled:
        res.record("firstpassword", "SKIP", note="RCM is off in the configuration")
        return res.finish()
    host = cl.cfg.rcm_host
    if cl.h(host)["os"] != "linux":
        res.record("firstpassword", "SKIP", note="the module action is for Linux hosts only")
        return res.finish()
    try:
        rc, r, _, out = cl.module(host, "92-ident", "first-password",
                                  {"rcm_dir": a.rcm_dir or cl.h(host)["paths"]["rcm"], "port": a.port},
                                  check=False, timeout=180)
        if rc != 0 or not isinstance(r, dict):
            raise TbError(f"first-password: {(out or '')[-400:]}")
        if not r.get("supported"):
            res.record("firstpassword", "SKIP", note="this RCM has no 'passwd' command: it is older than the rule")
            return res.finish()
        if r.get("error"):
            raise TbError(r["error"])

        def case(name, ok, note):
            res.record(name, "PASS" if ok else "FAIL", note=note)

        case("the first start prints the first password",
             r.get("log_first_password") is True, f"line in the log of RCM: {r.get('log_line') or '-'}")
        case("the new user must change the password",
             r.get("must_change_before") is True,
             f"user {r.get('user') or '-'}, must_change in users.json: {r.get('must_change_before')}")
        case("the login page shows the host name",
             r.get("login_host") is True, f"line Host with the short host name: {r.get('login_host')}")
        case("the login page does not show the password",
             r.get("login_no_rule") is True, f"no 'password2027' in the page: {r.get('login_no_rule')}")
        case("the CLI has no default password",
             r.get("cli_no_password_rc") == 2, f"status without a password: rc {r.get('cli_no_password_rc')}, want 2")
        case("Digest with the first password: 403 password_change_required",
             r.get("digest_first") == "password_change_required",
             f"status with the first password: rc {r.get('digest_first_rc')}, code {r.get('digest_first') or '-'}")
        case("the browser login goes to the password page",
             r.get("login_status") == 303 and r.get("login_location") == "/account/password",
             f"POST /login: HTTP {r.get('login_status')} to {r.get('login_location') or '-'}")
        case("hqbirdrcm passwd sets a new password",
             r.get("passwd_rc") == 0, f"passwd: rc {r.get('passwd_rc')} {r.get('passwd_out') or ''}")
        case("Digest with the new password works",
             r.get("digest_new_rc") == 0, f"status with the new password: rc {r.get('digest_new_rc')}")
        case("the first password no longer logs in",
             r.get("digest_first_after_rc") not in (0, None) and r.get("digest_first_after") != "password_change_required",
             f"status with the first password: rc {r.get('digest_first_after_rc')}, code {r.get('digest_first_after') or '-'}")
        case("must_change is cleared",
             r.get("must_change_after") is False, f"must_change in users.json: {r.get('must_change_after')}")
    except TbError as e:
        res.record("firstpassword", "FAIL", note=str(e)[:400])
    return res.finish()
