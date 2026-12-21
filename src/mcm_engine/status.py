"""`mcm-engine status` (#455): where an installation stands on the move to the paired link, and the next step."""
from __future__ import annotations

import os
import socket
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from . import identity, oldpath
from .backends import LINK_PATHS, Capability

PROBE_S = 3.0


# How long the old address must be watched and unused before status says to close it.
WATCH_S = 86400


@dataclass(frozen=True)
class Step:
    text: str
    done: bool = False


def _open(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), timeout=PROBE_S).close()
        return True
    except OSError:
        return False


def _key_at(port: int) -> tuple[bool, str]:
    """Whether a program answers on this port, and the pin of the key it shows (empty when it shows none)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    try:
        raw = socket.create_connection(("127.0.0.1", port), timeout=PROBE_S)
    except OSError:
        return False, ""
    with raw:
        try:
            with ctx.wrap_socket(raw) as conn:
                der = conn.getpeercert(binary_form=True)
                try:
                    conn.unwrap()
                except (OSError, ssl.SSLError):
                    pass
            return True, identity.pin_of_der(der) if der else ""
        except (OSError, ssl.SSLError, ValueError):
            return True, ""


def _beyond(port: int) -> bool:
    from .transport import _local_ipv4s

    return any(_open(ip, port) for ip in _local_ipv4s()[:2])


def _admin_at(port: int) -> bool:
    """Whether the program on this port of this machine is the admin UI: it says so in a header."""
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=PROBE_S)
    try:
        conn.request("GET", "/healthz")
        return conn.getresponse().getheader("Mcm-Listener") == "admin"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def uncovered(said: dict) -> list[dict]:
    """Each listener open beyond this machine that is not the encrypted port: what 6.0.0 refuses."""
    listeners = said["listeners"]
    return [{"listener": name, "port": listeners[name]["port"]} for name in ("plain", "admin")
            if listeners.get(name, {}).get("up") and listeners[name].get("beyond_this_machine")]


def gather(storage: Any, home: Path, *, port: int, tls_port: int, version: str, admin_port: int = 8090,
           env: Optional[Mapping[str, str]] = None, now: Optional[int] = None) -> dict:
    """What is true of this installation right now. Reads only: no key is made and nothing is written."""
    env = os.environ if env is None else env
    home = Path(home)
    try:
        pin = identity.pin(home)
    except identity.IdentityError:
        pin = ""
    lost = identity.survives(home)
    named = env.get("MCM_PUBLIC_URL", "").strip()
    if named:
        address = {"url": named, "source": "MCM_PUBLIC_URL"}
    else:
        from .transport import _local_ipv4s

        guess = f"https://{(_local_ipv4s() or ['127.0.0.1'])[0]}:{tls_port}"
        address = {"url": guess, "source": "guess_in_container" if identity._in_container() else "guess"}
    plain_up = _open("127.0.0.1", port)
    admin_up = bool(admin_port) and _admin_at(admin_port)
    answers, shown = _key_at(tls_port) if tls_port else (False, "")
    capabilities = getattr(storage, "capabilities", ())
    rows = storage.list_clients() if Capability.CLIENT_REGISTRY in capabilities else []
    seen = [r.last_seen_at for r in rows if r.revoked_at is None and r.last_seen_at]
    at = int(time.time()) if now is None else now
    used = {r.path: r for r in storage.list_link_use()} if Capability.LINK_USE in capabilities else {}
    paths = {p: {"requests": used[p].requests if p in used else 0,
                 "last_seen_at": used[p].last_seen_at if p in used else None,
                 "since": used[p].since if p in used else None} for p in LINK_PATHS}
    said = {
        "version": version, "paired_only": oldpath.paired_only(env), "paired_only_from": identity.PLAIN_OFF_RELEASE,
        "address": address,
        "listeners": {"encrypted": {"port": tls_port, "up": answers,
                                    "holds_key": bool(pin) and shown == pin},
                      "plain": {"port": port, "up": plain_up, "beyond_this_machine": plain_up and _beyond(port)},
                      "admin": {"port": admin_port, "up": admin_up, "beyond_this_machine": admin_up and _beyond(admin_port)}},
        "identity": {"dir": str(home), "pin": pin, "survives_restart": not lost, "why": lost},
        "clients": {"registry": Capability.CLIENT_REGISTRY in capabilities,
                    "paired": sum(1 for r in rows if r.revoked_at is None),
                    "revoked": sum(1 for r in rows if r.revoked_at is not None),
                    "admin": sum(1 for r in rows if r.revoked_at is None and r.admin),
                    "last_seen_at": max(seen) if seen else None},
        "paths": paths, "now": at,
    }
    step = next_step(said)
    return {**said, "uncovered": uncovered(said), "ready": step.done, "next": step.text}


def next_step(said: dict) -> Step:
    """The first thing still to do, in the order the move has to be made."""
    enc, plain, ident = said["listeners"]["encrypted"], said["listeners"]["plain"], said["identity"]
    old = said["paths"][oldpath.OLD]
    release = said["paired_only_from"]
    if not enc["up"] and not plain["up"]:
        return Step(f"nothing answers on port {plain['port']} or port {enc['port']} of this machine, so the server "
                    "is not running here. Start it (`mcm-engine serve`, or start its container), then run "
                    "`mcm-engine status` again. If it listens on other ports, name them: --port and --tls-port.")
    if not said["clients"].get("registry", True):
        return Step("this store cannot keep a list of paired clients, so no client can be paired with it.")
    if not enc["port"] or not enc["up"]:
        return Step("the encrypted port is off, so no client can be paired. Start the server without "
                    "MCM_TLS_PORT=0 and without --tls-port 0; it then listens on 8443.")
    if not enc["holds_key"]:
        return Step(f"another program answers on port {enc['port']}, not this server. Stop it, or give the server "
                    "another port with MCM_TLS_PORT, then start the server again.")
    if not ident["survives_restart"]:
        return Step(f"the server's key is in {ident['dir']}, where it is lost when the container is replaced, and "
                    "every client would have to be paired again. Mount a volume at that path, start the server "
                    "again, and only then pair clients.")
    if said["address"]["source"] == "guess_in_container":
        return Step("set MCM_PUBLIC_URL to the address clients use for the encrypted port, as "
                    "https://HOST:8443, and start the server again. From inside a container the server "
                    "cannot tell what that address is, and it goes into every pairing string.")
    if not said["clients"]["paired"]:
        return Step("pair the first client. Here: `mcm-engine pair --name NAME` prints one line. On the client: "
                    "`mcm-hook pair`, and paste the line. Then `mcm-hook status` there.")
    if old["requests"]:
        return Step(f"a client still uses the old address ({_count(old['requests'])} over plain HTTP from another "
                    f"machine since {_when(old['since'])}, the last {_ago(said['now'], old['last_seen_at'])}). Pair "
                    "it: `mcm-engine pair --name NAME` here, `mcm-hook pair` there, and take the old address out of "
                    "its settings. When every client is moved, `mcm-engine status --reset-counts` starts the count "
                    "again so that you can see it stay at nothing.")
    watched = said["now"] - old["since"] if old["since"] else 0
    if plain["beyond_this_machine"] and watched < WATCH_S:
        seen = f"in the {_span(watched)} it has been watched" if old["since"] else "yet, and it has not been watched"
        return Step(f"wait. No client has used the old address {seen}, which is too short to know that every "
                    "client has moved: one that is switched off has not been seen. Run `mcm-engine status` again "
                    "after a day of normal use. If the count is still nothing, start the server with "
                    "MCM_PLAIN_HOST=127.0.0.1 (or --plain-host 127.0.0.1) and stop publishing the plain port.")
    if plain["beyond_this_machine"]:
        return Step(f"no client has used the old address since {_when(old['since'])}. Close it: start the server "
                    "with MCM_PLAIN_HOST=127.0.0.1 (or --plain-host 127.0.0.1), and stop publishing the plain "
                    f"port. {release} refuses to start until that is done.")
    admin = said["listeners"].get("admin", {})
    if admin.get("up") and admin.get("beyond_this_machine"):
        return Step(f"the admin UI on port {admin['port']} is open beyond this machine as plain HTTP with no login. "
                    "Stop it, and reach the admin pages over the paired link: `mcm-engine clients admin NAME` here, "
                    "then `mcm-hook admin` on that client. Or start it with --host 127.0.0.1 (or "
                    "MCM_ADMIN_HOST=127.0.0.1) and reach it with `ssh -L` or `kubectl port-forward`. "
                    f"{release} refuses to start it anywhere else.")
    return Step(f"nothing. Every client that connects is paired, and this installation is ready for {release}.", True)


def _count(n: int) -> str:
    return f"{n} request" + ("" if n == 1 else "s")


def _when(seconds: Optional[int]) -> str:
    from datetime import datetime, timezone

    if not seconds:
        return "the count began"
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _span(gap: int) -> str:
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if gap >= size:
            n = gap // size
            return f"{n} {word}{'' if n == 1 else 's'}"
    return "less than a minute"


def _ago(now: int, then: Optional[int]) -> str:
    return f"{_span(max(0, now - then))} ago" if then else "never"


def admin_line(said: dict) -> str:
    """How the admin pages are reached over the paired link, and by how many clients (#475)."""
    marked = said["clients"].get("admin", 0)
    if marked:
        return (f"Admin pages: shown to {marked} paired client{'' if marked == 1 else 's'}, each with `mcm-hook admin` "
                "on its own machine. `mcm-engine clients list` says which.")
    return ("Admin pages: shown to no client. `mcm-engine clients admin NAME` lets a paired client see them; "
            "on that machine `mcm-hook admin` opens them.")


def render(said: dict) -> str:
    """The report for a person: no word that needs knowing how the link is made."""
    enc, plain, ident = said["listeners"]["encrypted"], said["listeners"]["plain"], said["identity"]
    clients, paths, release = said["clients"], said["paths"], said["paired_only_from"]
    lines = []
    source = {"MCM_PUBLIC_URL": "from MCM_PUBLIC_URL"}.get(
        said["address"]["source"], "a guess from this machine's network; set MCM_PUBLIC_URL to say")
    lines.append(f"Address clients are given: {said['address']['url']} ({source})")
    if not enc["port"]:
        lines.append("Encrypted port: off")
    elif not enc["up"]:
        lines.append(f"Encrypted port {enc['port']}: not answering")
    elif not enc["holds_key"]:
        lines.append(f"Encrypted port {enc['port']}: up, but the program there does not hold this server's key")
    else:
        lines.append(f"Encrypted port {enc['port']}: up, for paired clients only")
    if not plain["up"]:
        lines.append(f"Plain port {plain['port']}: not answering")
    elif plain["beyond_this_machine"]:
        lines.append(f"Plain port {plain['port']}: up, and open beyond this machine. What is sent there can be read "
                     f"on the way. From {release} it is served on this machine only.")
    else:
        lines.append(f"Plain port {plain['port']}: up, on this machine only")
    admin = said["listeners"].get("admin", {})
    if admin.get("up") and admin.get("beyond_this_machine"):
        lines.append(f"Admin UI port {admin['port']}: up, and open beyond this machine with no login. From {release} "
                     "it is served on this machine only.")
    elif admin.get("up"):
        lines.append(f"Admin UI port {admin['port']}: up, on this machine only")
    if clients.get("registry", True) and clients.get("paired"):
        lines.append(admin_line(said))
    if not ident["pin"]:
        lines.append(f"Server key: none yet in {ident['dir']}; the server makes it on its first start")
    elif ident["survives_restart"]:
        lines.append(f"Server key: in {ident['dir']}, which survives a restart. Key pin: {ident['pin']}")
    else:
        lines.append(f"Server key: in {ident['dir']}, which does NOT survive this container being replaced")
    lines.append(f"Clients: {clients['paired']} paired"
                 + (f", {clients['revoked']} revoked" if clients["revoked"] else "")
                 + (f"; one was last here {_ago(said['now'], clients['last_seen_at'])}" if clients["last_seen_at"] else ""))
    old, paired, local = paths[oldpath.OLD], paths[oldpath.PAIRED], paths[oldpath.LOCAL]
    since = f" since {_when(old['since'])}" if old["since"] else ""
    if old["requests"]:
        lines.append(f"Old address (plain HTTP from another machine): {_count(old['requests'])}{since}, "
                     f"the last {_ago(said['now'], old['last_seen_at'])}")
    else:
        lines.append(f"Old address (plain HTTP from another machine): not used{since}")
    lines.append(f"Paired link: {_count(paired['requests'])}"
                 + (f", the last {_ago(said['now'], paired['last_seen_at'])}" if paired["last_seen_at"] else ""))
    lines.append(f"Plain HTTP from this machine: {_count(local['requests'])} (health checks are not counted)")
    setting = (f"Plain HTTP beyond this machine: refused ({oldpath.SWITCH} is on)" if said["paired_only"] else
               f"Plain HTTP beyond this machine: still allowed in {said['version']}; refused from {release} "
               f"({oldpath.SWITCH}=1 tries that now)")
    lines.append(setting)
    lines.append("Next step: " + next_step(said).text)
    return "\n".join(lines)
