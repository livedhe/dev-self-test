#!/usr/bin/env python3
"""自测连接配置：统一配置文件 + 项目自动识别。只用标准库，被 ro_sql.py、ro_redis.py 引用。

配置文件（INI）默认在 ~/.selftest/config.ini，可用环境变量 SELFTEST_CONFIG 指定。
每个项目一段，库或缓存有多个时用别名：

  [my-project:db]            默认库           [my-project:db:order]   别名为 order 的库
  [my-project:redis]         默认缓存         [my-project:redis:lock] 别名为 lock 的缓存

  db 段的键：env host port user password password_env name ssl ssl_ca
  redis 段的键：env host port user password password_env db
  ssl 取值 preferred（默认，优先 TLS，服务器不支持时退回明文）、required（必须 TLS）、disabled；ssl_ca 为 CA 证书路径（可选）。
  redis 的 user 用于 Redis 6 的 ACL 账号（建议使用只读账号），不填则只用密码。

db 段的账号可以是只读也可以是可写。ro_sql.py 不依赖账号权限：它强制只执行单条 SELECT，
并在服务端开启只读事务，所以即使账号可写，脚本也不会写库。集成测试需要可写账号，用前先 SHOW GRANTS 预检，
不可写时用环境变量 SELFTEST_DB_USER、SELFTEST_DB_PASSWORD 覆盖（环境变量优先于配置文件）。

真实流程自测（见 reference/real-flow.md、reference/integration-test.md）新增两类段：
  [my-project:consul]     测试环境 Consul，键：env host port token token_env
  [my-project:http]       已部署服务的访问地址，键：env base_url auth_header_env
                          auth_header_env 填一个环境变量名，值形如 "Authorization: Bearer xxx"，不写明文
  env 只能是 test 或 uat。password_env 填一个环境变量的名字，值从该变量读取（不想把明文写进文件时用）。
  注释只能整行以 # 开头，不支持行尾注释。

项目识别顺序，取第一个在配置文件里有对应段的名字：
  1. --project 参数   2. 环境变量 SELFTEST_PROJECT
  3. 项目自测配置（.kiro/self-test-profile.md 或 docs/self-test-profile.md）里的「项目标识」
  4. Spring 配置里的 spring.application.name（bootstrap / application / override 的 yml、yaml、properties，
     多模块项目里每个模块的名字都会作为候选）
  5. git 远程仓库名
  6. git 仓库根目录名（或当前目录名）

取值优先级：环境变量 > 配置文件。环境变量名 SELFTEST_DB_[别名_]HOST 等，SELFTEST_REDIS_[别名_]HOST 等，SELFTEST_ENV。

命令：
  selftest_config.py --init [--project NAME]    创建配置文件（权限 600，不覆盖已有文件）；
                                                带 --project 且该项目没有段时，追加一份空白模板
  selftest_config.py --where [--project NAME]   显示用到的配置文件、识别到的项目、每个字段的来源；不显示密码和账号
  selftest_config.py --export consul|http|db [--project NAME]
                                                输出 export 语句，只能放在启动脚本的 eval "$(...)" 里使用，
                                                不要单独运行，否则连接信息会出现在终端或对话里
"""
import argparse
import configparser
import os
import re
import stat
import subprocess
import sys

DEFAULT_PATH = "~/.selftest/config.ini"

FIELDS = {
    "db": {"required": ("HOST", "USER", "PASSWORD", "NAME"), "defaults": {"PORT": "3306", "SSL": "preferred"},
           "all": ("HOST", "PORT", "USER", "PASSWORD", "NAME", "SSL", "SSL_CA")},
    "redis": {"required": ("HOST",), "defaults": {"PORT": "6379", "DB": "0"},
              "all": ("HOST", "PORT", "USER", "PASSWORD", "DB")},
}
FIELDS["consul"] = {"required": ("HOST",), "defaults": {"PORT": "8500"},
                    "all": ("HOST", "PORT", "TOKEN")}
FIELDS["http"] = {"required": ("BASE_URL",), "defaults": {},
                  "all": ("BASE_URL", "AUTH_HEADER")}
SAFE_TO_SHOW = {"HOST", "PORT", "NAME", "DB", "SSL", "SSL_CA", "BASE_URL"}
# 取值时除 password_env 外还支持的「间接环境变量」字段：配置里写环境变量名，值从该变量读取
INDIRECT_ENV = {"PASSWORD": "password_env", "TOKEN": "token_env", "AUTH_HEADER": "auth_header_env"}
ENV_PREFIX = {"db": "DB", "redis": "REDIS", "consul": "CONSUL", "http": "HTTP"}


class ConfigError(Exception):
    pass


def config_path():
    return os.path.expanduser(os.environ.get("SELFTEST_CONFIG") or DEFAULT_PATH)


def _run(cmd):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


SPRING_FILE_RE = re.compile(r"^(bootstrap|application|override)([-.][\w.-]+)?\.(ya?ml|properties)$")
SKIP_DIRS = {"target", "build", "node_modules", ".git", ".idea", ".kiro", "out"}


def _clean_value(v):
    v = v.split(" #")[0].strip().strip("\"'")
    return v if v and not v.startswith("${") else None


def _yaml_app_name(text):
    """从 YAML 文本里取 spring.application.name，不依赖 PyYAML。支持嵌套写法和 spring.application.name: x 的单行写法。"""
    stack = []  # [(indent, key)]
    for raw in text.splitlines():
        if raw.strip() == "---":
            stack = []
            continue
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^(\s*)([\w.\-]+):\s*(.*)$", raw)
        if not m:
            continue
        indent, key, val = len(m.group(1)), m.group(2), m.group(3)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = [k for _, k in stack] + key.split(".")
        if path == ["spring", "application", "name"] and val.strip():
            return _clean_value(val)
        stack.append((indent, key))
    return None


def spring_app_names(top):
    """在仓库里查找 Spring 配置文件，返回 [(应用名, 相对路径)]。最多向下 5 层。"""
    found = []
    top = os.path.abspath(top)
    for dirpath, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        if dirpath[len(top):].count(os.sep) > 5:
            dirs[:] = []
            continue
        for f in sorted(files):
            if not SPRING_FILE_RE.match(f):
                continue
            path = os.path.join(dirpath, f)
            try:
                text = open(path, encoding="utf-8").read()
            except Exception:
                continue
            if f.endswith(".properties"):
                m = re.search(r"^\s*spring\.application\.name\s*[=:]\s*(.+)$", text, re.M)
                name = _clean_value(m.group(1)) if m else None
            else:
                name = _yaml_app_name(text)
            if name:
                found.append((name, os.path.relpath(path, top)))
    return found


def project_candidates(cli_project=None):
    """返回 (候选名, 来源) 列表，按优先级。"""
    out = []

    def add(name, src):
        if name and name.lower() not in [n.lower() for n, _ in out]:
            out.append((name, src))

    add(cli_project, "--project")
    add(os.environ.get("SELFTEST_PROJECT"), "SELFTEST_PROJECT")
    top = _run(["git", "rev-parse", "--show-toplevel"]) or os.getcwd()
    for rel in (".kiro/self-test-profile.md", "docs/self-test-profile.md"):
        p = os.path.join(top, rel)
        if os.path.isfile(p):
            m = re.search(r"项目标识[^:：\n]*[:：]\s*`?([^\s`]+)`?", open(p, encoding="utf-8").read())
            if m:
                add(m.group(1), rel)
                break
    for name, rel in spring_app_names(top):
        add(name, "spring.application.name（%s）" % rel)
    url = _run(["git", "-C", top, "config", "--get", "remote.origin.url"])
    if url:
        add(re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1]), "git 远程仓库名")
    add(os.path.basename(top.rstrip("/")), "目录名")
    return out


def load_config():
    """返回 (ConfigParser 或 None, 路径)。权限过宽时抛 ConfigError。"""
    path = config_path()
    if not os.path.isfile(path):
        return None, path
    if os.name == "posix" and stat.S_IMODE(os.stat(path).st_mode) & 0o077:
        raise ConfigError("配置文件 %s 的权限过宽（含密码），请执行 chmod 600 %s 后重试" % (path, path))
    cp = configparser.ConfigParser(interpolation=None)  # 密码里可能有 %
    cp.read(path, encoding="utf-8")
    return cp, path


def pick_project(cp, cli_project=None):
    """返回 (项目名, 来源, 候选列表)。cp 为 None 或没有匹配时项目名为 None。"""
    cands = project_candidates(cli_project)
    if cp is not None:
        known = {s.split(":")[0].lower(): s.split(":")[0] for s in cp.sections()}
        for name, src in cands:
            if name.lower() in known:
                return known[name.lower()], src, cands
    return None, None, cands


def _section_name(cp, project, kind, alias):
    want = ":".join([project.lower(), kind] + ([alias.lower()] if alias else []))
    for s in cp.sections():
        if s.lower() == want:
            return s
    return None


def resolve(kind, alias=None, cli_project=None):
    """返回连接参数字典（键为大写字段名）。缺失或不合规时抛 ConfigError，消息里不含任何值。"""
    spec = FIELDS[kind]
    cp, path = load_config()
    project, src, cands = pick_project(cp, cli_project)
    section = _section_name(cp, project, kind, alias) if project else None
    sect = cp[section] if section else {}

    prefix = "SELFTEST_%s_%s" % (ENV_PREFIX[kind], (alias.upper() + "_") if alias else "")
    vals, missing = {}, []
    for f in spec["all"]:
        v = os.environ.get(prefix + f)
        if not v and f in INDIRECT_ENV:
            ref = sect.get(INDIRECT_ENV[f]) if sect else None
            if ref:
                v = os.environ.get(ref)
                if not v:
                    raise ConfigError("配置里 %s 指向的环境变量 %s 未设置" % (INDIRECT_ENV[f], ref))
        if not v:
            v = (sect.get(f.lower()) or "").strip() if sect else ""
        if not v:
            v = spec["defaults"].get(f, "")
        vals[f] = v
        if f in spec["required"] and not v:
            missing.append(f)

    if missing:
        label = ("[%s]" % section) if section else "（没有找到匹配的配置段）"
        tried = "、".join(n for n, _ in cands)
        hint = ""
        if not cp:
            hint = "配置文件 %s 不存在，可执行 python3 scripts/selftest_config.py --init 创建。" % path
        elif not project:
            hint = "配置文件里没有这些名字对应的项目：%s。可执行 selftest_config.py --init --project <名字> 追加模板。" % tried
        raise ConfigError("缺少 %s 连接参数：%s。%s 配置段 %s，或设置对应的 %s* 环境变量。请自行填写，不要把值发给我。"
                          % (kind, "、".join(missing), hint, label, prefix))
    env = os.environ.get("SELFTEST_ENV") or ((sect.get("env") or "").strip() if sect else "")
    if env not in ("test", "uat"):
        raise ConfigError("环境标识必须是 test 或 uat（来自 SELFTEST_ENV 或配置段的 env），当前为 %r。禁止连接其他环境。" % env)
    if kind == "db":
        vals["SSL"] = vals["SSL"].lower()
        if vals["SSL"] not in ("preferred", "required", "disabled"):
            raise ConfigError("ssl 只能是 preferred、required 或 disabled，当前为 %r" % vals["SSL"])

    vals["_project"], vals["_source"] = project, src
    return vals


TEMPLATE_HEAD = """# dev-self-test 连接配置。含密码，请保持权限 600，不要提交到仓库。
# 每个项目一段；多个库或缓存用别名，例如 [项目名:db:order]。
# 项目名按顺序匹配：--project、SELFTEST_PROJECT、项目自测配置里的「项目标识」、git 远程仓库名、目录名。
# env 只能是 test 或 uat。password_env 填环境变量名，用来代替明文 password。
# 注释只能整行以 # 开头。

"""


def project_block(name):
    return """[%(n)s:db]
env = test
host =
port = 3306
user =
password =
# password_env =
name =
# ssl 可选：preferred（默认）、required、disabled；ssl_ca 为 CA 证书路径
# ssl = preferred
# ssl_ca =

[%(n)s:redis]
env = test
host =
port = 6379
# Redis 6 的 ACL 账号，没有则不填
# user =
password =
db = 0

# 以下两段只在做真实流程自测时才需要，用不到可以删掉。
# 上面 db 段的账号可以只读；做集成测试需要可写账号时，用环境变量 SELFTEST_DB_USER、SELFTEST_DB_PASSWORD 覆盖。只读脚本不受账号权限影响，始终只读。

# 测试环境 Consul，用于本地启动服务：token 不写明文，改写 token_env = 环境变量名
# [%(n)s:consul]
# env = test
# host =
# port = 8500
# token_env =

# 已部署服务的访问地址；auth_header_env 指向存放完整请求头的环境变量名，如 "Authorization: Bearer xxx"
# [%(n)s:http]
# env = test
# base_url =
# auth_header_env =

""" % {"n": name}


def cmd_init(cli_project):
    path = config_path()
    created = False
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(TEMPLATE_HEAD)
        created = True
        print("已创建 %s（权限 600）" % path)
    cp, _ = load_config()
    name = cli_project or pick_project(cp, None)[0] or project_candidates(None)[0][0]
    if cp is None or not any(s.split(":")[0].lower() == name.lower() for s in cp.sections()):
        with open(path, "a", encoding="utf-8") as f:
            f.write(project_block(name))
        print("已追加项目 %s 的空白模板，请编辑 %s 填写 host、user、password、name 等。" % (name, path))
    elif not created:
        print("项目 %s 已有配置，未做改动。" % name)
    return 0


def cmd_where(cli_project):
    try:
        cp, path = load_config()
    except ConfigError as e:
        print(str(e))
        return 3
    print("配置文件：%s（%s）" % (path, "存在" if cp is not None else "不存在"))
    project, src, cands = pick_project(cp, cli_project)
    print("候选项目名：" + "、".join("%s（%s）" % c for c in cands))
    print("使用的项目：%s" % ("%s（来自 %s）" % (project, src) if project else "无（配置文件里没有匹配的段）"))
    if cp is None or not project:
        return 0
    for kind in ("db", "redis", "consul", "http"):
        sections = [s for s in cp.sections()
                    if s.split(":")[0].lower() == project.lower()
                    and len(s.split(":")) > 1 and s.split(":")[1].lower() == kind]
        for s in sections:
            parts = s.split(":")
            alias = parts[2] if len(parts) > 2 else None
            print("\n[%s]" % s)
            sect = cp[s]
            prefix = "SELFTEST_%s_%s" % (ENV_PREFIX[kind], (alias.upper() + "_") if alias else "")
            for f in FIELDS[kind]["all"]:
                ref = sect.get(INDIRECT_ENV[f]) if f in INDIRECT_ENV else None
                if os.environ.get(prefix + f):
                    state = "环境变量 %s%s" % (prefix, f)
                elif ref:
                    state = "环境变量 %s（%s）" % (ref, "已设置" if os.environ.get(ref) else "未设置")
                elif (sect.get(f.lower()) or "").strip():
                    state = "配置文件" + ("：" + sect.get(f.lower()).strip() if f in SAFE_TO_SHOW else "")
                elif f in FIELDS[kind]["defaults"]:
                    state = "默认值 " + FIELDS[kind]["defaults"][f]
                else:
                    state = "缺失" if f in FIELDS[kind]["required"] else "未设置"
                print("  %-9s %s" % (f.lower(), state))
            env = os.environ.get("SELFTEST_ENV") or (sect.get("env") or "").strip()
            print("  %-9s %s" % ("env", env if env in ("test", "uat") else "非法或缺失（必须是 test 或 uat）"))
    return 0


def _q(v):
    return "'" + str(v).replace("'", "'\\''") + "'"


def cmd_export(kind, cli_project):
    """输出 export 语句供启动脚本 eval。只在 stdout 输出，错误信息不含任何值。"""
    try:
        v = resolve(kind, None, cli_project)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 3
    if kind == "consul":
        host = v["HOST"].replace("http://", "").replace("https://", "").rstrip("/")
        port = v["PORT"]
        if host.count(":") == 1 and host.rsplit(":", 1)[1].isdigit():
            host, port = host.rsplit(":", 1)
        lines = {"SPRING_CLOUD_CONSUL_HOST": host, "SPRING_CLOUD_CONSUL_PORT": port}
        if v.get("TOKEN"):
            lines["SPRING_CLOUD_CONSUL_TOKEN"] = v["TOKEN"]
    elif kind == "http":
        lines = {"SELFTEST_BASE_URL": v["BASE_URL"].rstrip("/")}
        if v.get("AUTH_HEADER"):
            lines["SELFTEST_AUTH_HEADER"] = v["AUTH_HEADER"]
    else:  # db
        lines = {"SELFTEST_DB_%s" % k: v[k] for k in ("HOST", "PORT", "USER", "PASSWORD", "NAME", "SSL") if v.get(k)}
        lines["SELFTEST_ENV"] = os.environ.get("SELFTEST_ENV") or ""
        lines = {k: x for k, x in lines.items() if x}
    for k, val in lines.items():
        print("export %s=%s" % (k, _q(val)))
    return 0


def main():
    ap = argparse.ArgumentParser(description="自测连接配置")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--where", action="store_true")
    ap.add_argument("--export", choices=("consul", "http", "db"))
    ap.add_argument("--project")
    a = ap.parse_args()
    if a.export:
        return cmd_export(a.export, a.project)
    if a.init:
        return cmd_init(a.project)
    if a.where:
        return cmd_where(a.project)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
