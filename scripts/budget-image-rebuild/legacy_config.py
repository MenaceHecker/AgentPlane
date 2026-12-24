"""The V1 compatibility records that the classic Moby v28.0.4 `docker save` writes beside an image, derived from the
image config alone (image/tarexport/save.go saveImage, image/v1 CreateID, image.V1Image, layer.CreateChainID; see
exporter-profile/provenance.json). It reproduces Go's encoding/json for exactly those types and refuses every input it
cannot reproduce byte for byte; it never searches for a matching hash. Standard library only.
"""
import datetime
import hashlib
import json
import re

MAX_CONFIG = 64 << 10
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CREATED = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]{1,9})?Z")
# time.Unix(0, 0) is rendered in the daemon's local zone. EPOCH is its form for a UTC daemon; the harness reads the actual
# form from the daemon's own exporter (the probe) and derives every record from that.
EPOCH = "1970-01-01T00:00:00Z"
EPOCH_FORM = re.compile(r"(19(?:69-12-31|70-01-01)T[0-9]{2}:[0-9]{2}:[0-9]{2})(Z|[+-][0-9]{2}:[0-9]{2})")


class Unreproducible(ValueError):
    pass


class _Epoch(str):
    """The daemon's rendering of the Unix epoch; a config value is never one of these."""


def epoch_ok(text):
    """Go's RFC 3339 form of instant 0 in a real zone: the wall clock equals the offset (sub-minute offsets are cut)."""
    m = EPOCH_FORM.fullmatch(text) if isinstance(text, str) else None
    if not m:
        return False
    try:
        wall = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    zone = m.group(2)
    minutes = 0
    if zone != "Z":
        hours, mins = int(zone[1:3]), int(zone[4:6])
        minutes = (hours * 60 + mins) * (-1 if zone[0] == "-" else 1)
        if mins > 59 or not -12 * 60 <= minutes <= 14 * 60 or minutes == 0:
            return False
    return abs((wall - datetime.datetime(1970, 1, 1)).total_seconds() - minutes * 60) < (60 if minutes else 1)


# (JSON key, kind, omitempty) in Go struct order. A struct value is never "empty" to encoding/json.
HEALTH = (("Test", "list", True), ("Interval", "int", True), ("Timeout", "int", True), ("StartPeriod", "int", True),
          ("StartInterval", "int", True), ("Retries", "int", True))
CONTAINER = (("Hostname", "str", False), ("Domainname", "str", False), ("User", "str", False), ("AttachStdin", "bool", False),
             ("AttachStdout", "bool", False), ("AttachStderr", "bool", False), ("ExposedPorts", "set", True), ("Tty", "bool", False),
             ("OpenStdin", "bool", False), ("StdinOnce", "bool", False), ("Env", "list", False), ("Cmd", "list", False),
             ("Healthcheck", "health", True), ("ArgsEscaped", "bool", True), ("Image", "str", False), ("Volumes", "set", False),
             ("WorkingDir", "str", False), ("Entrypoint", "list", False), ("NetworkDisabled", "bool", True), ("MacAddress", "str", True),
             ("OnBuild", "list", False), ("Labels", "map", False), ("StopSignal", "str", True), ("StopTimeout", "intptr", True),
             ("Shell", "list", True))
V1IMAGE = (("id", "str", True), ("parent", "str", True), ("comment", "str", True), ("created", "time", False),
           ("container", "str", True), ("container_config", "struct", False), ("docker_version", "str", True), ("author", "str", True),
           ("config", "ptr", True), ("architecture", "str", True), ("variant", "str", True), ("os", "str", True), ("Size", "int", True))
# Keys the engine decodes into Image, not V1Image: present in a config, absent from a record.
IMAGE_ONLY = ("rootfs", "history", "os.version", "os.features")


def go_string(s):
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        raise Unreproducible("a string holds an unpaired surrogate") from None
    out = json.dumps(s, ensure_ascii=False)
    for ch, esc in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        out = out.replace(ch, esc)
    return out


def go_object(pairs):
    return "{" + ",".join(go_string(k) + ":" + v for k, v in pairs) + "}"


def _expect(ok, key):
    if not ok:
        raise Unreproducible("the config's %r has a type the reference model does not reproduce" % key)


def _integer(v, key):
    _expect(type(v) is int and -(1 << 63) <= v < (1 << 63), key)
    return v


def _value(key, kind, v):
    """(encoded JSON, is_empty) for one field; `v` is None when the key is absent or null, as Go leaves the zero value."""
    if kind == "str":
        _expect(v is None or isinstance(v, str), key)
        return go_string(v or ""), not v
    if kind == "bool":
        _expect(v is None or type(v) is bool, key)
        return ("true" if v else "false"), not v
    if kind == "int":
        n = 0 if v is None else _integer(v, key)
        return str(n), n == 0
    if kind == "intptr":
        return ("null", True) if v is None else (str(_integer(v, key)), False)
    if kind == "list":                       # nil and empty differ unless the field is omitempty
        if v is None:
            return "null", True
        _expect(isinstance(v, list) and all(isinstance(x, str) for x in v), key)
        return "[" + ",".join(go_string(x) for x in v) + "]", not v
    if kind == "map":
        if v is None:
            return "null", True
        _expect(isinstance(v, dict) and all(isinstance(x, str) for x in v.values()), key)
        return go_object((k, go_string(v[k])) for k in sorted(v)), not v
    if kind == "set":
        if v is None:
            return "null", True
        _expect(isinstance(v, dict) and all(x == {} for x in v.values()), key)
        return go_object((k, "{}") for k in sorted(v)), not v
    if kind == "time":
        if isinstance(v, _Epoch):
            return go_string(str(v)), False
        if v is None:
            return "null", True
        m = CREATED.fullmatch(v) if isinstance(v, str) else None
        _expect(m is not None, key)
        try:
            datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            raise Unreproducible("the config's %r is not a real time" % key) from None
        frac = (m.group(2) or "").rstrip("0").rstrip(".")
        return go_string(m.group(1) + frac + "Z"), False
    if kind == "health":
        if v is None:
            return "null", True
        return _struct(key, HEALTH, v), False
    if kind == "struct":
        return _struct(key, CONTAINER, {} if v is None else v), False
    if v is None:                            # kind == "ptr"
        return "null", True
    return _struct(key, CONTAINER, v), False


def _fields(key, schema, obj):
    """[(key, encoded)] in struct order. An unknown key is refused: Go would match some of them case-insensitively."""
    _expect(isinstance(obj, dict), key)
    unknown = sorted(set(obj) - {f[0] for f in schema})
    if unknown:
        raise Unreproducible("the config's %r has keys outside the reference model: %s" % (key, unknown))
    out = []
    for name, kind, omit in schema:
        text, empty = _value(name, kind, obj.get(name))
        if not (omit and empty):
            out.append((name, text))
    return out


def _struct(key, schema, obj):
    return go_object(_fields(key, schema, obj))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _unique(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise Unreproducible("the config repeats a JSON key")
    return d


def legacy_records(config_bytes, epoch=EPOCH):
    """The complete expected inventory, one record per layer prefix, in layer order, for a daemon rendering the Unix
    epoch as `epoch`."""
    if not epoch_ok(epoch):
        raise Unreproducible("the epoch form %r is not the Unix epoch in any zone" % (epoch,))
    if len(config_bytes) > MAX_CONFIG:
        raise Unreproducible("the config exceeds the metadata ceiling")
    try:
        cfg = json.loads(config_bytes.decode("utf-8"), object_pairs_hook=_unique)
    except Unreproducible:
        raise
    except (ValueError, RecursionError) as exc:
        raise Unreproducible("the config is not one JSON document: %s" % exc) from None
    _expect(isinstance(cfg, dict), "config")
    rootfs = cfg.get("rootfs")
    diff_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
    _expect(isinstance(diff_ids, list) and bool(diff_ids) and all(isinstance(d, str) and DIGEST.fullmatch(d) for d in diff_ids), "rootfs")
    _expect(isinstance(cfg.get("os"), str) and bool(cfg.get("os")), "os")
    if "id" in cfg or "parent" in cfg:
        raise Unreproducible("the config carries an id or parent, which this single-image export never has")
    top = {k: v for k, v in cfg.items() if k not in IMAGE_ONLY}

    out, chain, parent = [], None, None
    for i, diff in enumerate(diff_ids):
        chain = diff if chain is None else "sha256:" + _sha((chain + " " + diff).encode())
        # Only the final record carries the image's own V1 fields; the others are the zero value created at the epoch.
        image = dict(top) if i == len(diff_ids) - 1 else {"created": _Epoch(epoch)}
        # CreateID: the record re-read as a map, with layer_id and the algorithm-prefixed parent added, keys sorted.
        raw = dict(_fields("config", V1IMAGE, image), layer_id=go_string(chain))
        if parent:
            raw["parent"] = go_string(parent)
        legacy = "sha256:" + _sha(go_object((k, raw[k]) for k in sorted(raw)).encode("utf-8"))
        image["id"] = legacy[7:]
        if parent:
            image["parent"] = parent[7:]
        image["os"] = cfg["os"]                 # assigned after CreateID, so it is not part of the legacy ID
        data = _struct("config", V1IMAGE, image).encode("utf-8")
        if len(data) > MAX_CONFIG:
            raise Unreproducible("a compatibility record exceeds the metadata ceiling")
        digest = _sha(data)
        out.append({"layer_index": i, "chain_id": chain, "legacy_id": legacy, "path": "blobs/sha256/" + digest,
                    "sha256": digest, "bytes": len(data), "text": data.decode("utf-8")})
        parent = legacy
    return out
