#!/usr/bin/env python3
"""只读 SQL 查询（MySQL）。

校验部分只用标准库。执行时按顺序选驱动：已安装的 pymysql → 本 skill 自带的 pymysql（scripts/vendor，Python 3.9+）
→ mysql 命令行；都不可用则报缺什么并退出（不自行安装）。

用法：
  ro_sql.py --check "SELECT 1"                 只校验，不连库（不需要环境变量）
  ro_sql.py "SELECT ... WHERE id = 1"          执行并输出 Markdown 表格
  ro_sql.py --alias ORDER --json "SELECT ..."  使用 SELFTEST_DB_ORDER_* 变量，输出 JSON
  ro_sql.py --mask card_no,remark "SELECT ..." 额外指定需要完全隐藏的列

连接信息来自统一配置文件（默认 ~/.selftest/config.ini，按项目自动识别）或环境变量，环境变量优先。
详见 selftest_config.py 的说明；查看当前用到哪份配置：python3 selftest_config.py --where
  --project NAME 手动指定项目；--alias X 选择别名库（配置段 [项目:db:X] 或变量 SELFTEST_DB_X_*）
  环境标识必须是 test 或 uat，否则拒绝连接。

防全表扫描：SELECT / WITH 语句执行前先跑 EXPLAIN，预估扫描行数超过 --max-scan-rows（默认 100000）就拒绝执行，
请改用主键或带索引的业务键作为条件。调大这个值前必须先征得用户同意。

退出码：0 成功；2 校验拒绝；3 环境或工具缺失；4 执行失败。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import selftest_config  # noqa: E402

ALLOWED_START = ("SELECT", "WITH", "SHOW", "DESC", "DESCRIBE", "EXPLAIN")

# 出现在语句任意位置（字符串、注释之外）即拒绝
FORBIDDEN_WORDS = (
    "INSERT", "UPDATE", "DELETE", "REPLACE", "DROP", "ALTER", "TRUNCATE", "CREATE",
    "GRANT", "REVOKE", "CALL", "LOAD", "SET", "LOCK", "UNLOCK", "RENAME", "HANDLER",
    "DO", "PREPARE", "EXECUTE", "DEALLOCATE", "OUTFILE", "DUMPFILE",
    "SLEEP", "BENCHMARK", "GET_LOCK", "RELEASE_LOCK", "LOAD_FILE",
)
FORBIDDEN_PHRASES = (
    re.compile(r"\bFOR\s+UPDATE\b", re.I),
    re.compile(r"\bFOR\s+SHARE\b", re.I),
    re.compile(r"\bLOCK\s+IN\s+SHARE\s+MODE\b", re.I),
    re.compile(r"\bINTO\s+@", re.I),
)

# 列名脱敏规则：完全隐藏 / 只留末 4 位
FULL_MASK_RE = re.compile(
    r"(pwd|passw|secret|token|cookie|ssn|phone|mobile|email|id_?no|id_?card|passport|"
    r"birth|address|license|tax)", re.I)
LAST4_RE = re.compile(r"(account|acct|card|bank|iban)", re.I)


def strip_literals_and_comments(sql):
    """去掉字符串字面量和注释，返回只含 SQL 结构的文本。"""
    out = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in ("'", '"', "`"):
            q = c
            i += 1
            while i < n:
                if sql[i] == "\\" and q != "`":
                    i += 2
                    continue
                if sql[i] == q:
                    if i + 1 < n and sql[i + 1] == q:  # 转义的引号
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            out.append(" ")  # 字面量替换为空格
        elif sql.startswith("--", i) and (i + 2 >= n or sql[i + 2] in " \t\r\n"):
            while i < n and sql[i] != "\n":
                i += 1
        elif c == "#":
            while i < n and sql[i] != "\n":
                i += 1
        elif sql.startswith("/*", i):
            if sql.startswith("/*!", i) or sql.startswith("/*+", i):
                raise ValueError("不允许 /*! */ 或 /*+ */ 形式的注释（可能被服务端执行）")
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def validate(sql):
    """通过返回 None；否则返回拒绝原因。"""
    if not sql or not sql.strip():
        return "SQL 为空"
    try:
        body = strip_literals_and_comments(sql)
    except ValueError as e:
        return str(e)
    body = body.strip().rstrip(";").strip()
    if ";" in body:
        return "只允许单条语句"
    words = re.findall(r"[A-Za-z_][A-Za-z_0-9]*", body)
    if not words:
        return "无法解析语句"
    if words[0].upper() not in ALLOWED_START:
        return "只允许以 %s 开头，当前为 %s" % ("/".join(ALLOWED_START), words[0].upper())
    if words[0].upper() in ("SHOW", "DESC", "DESCRIBE"):
        return None  # 这三类语句本身不能修改数据，且已确认是单条语句
    upper = set(w.upper() for w in words)
    for w in FORBIDDEN_WORDS:
        if w in upper:
            return "包含禁止的关键字：" + w
    for p in FORBIDDEN_PHRASES:
        if p.search(body):
            return "包含禁止的子句：" + p.pattern
    return None


def mask_value(col, value, extra_mask):
    if value is None:
        return None
    name = col or ""
    if name.lower() in extra_mask or FULL_MASK_RE.search(name):
        return "******"
    if LAST4_RE.search(name):
        s = str(value)
        return "*" * max(len(s) - 4, 0) + s[-4:]
    return value


def import_pymysql():
    """已安装的优先，其次 skill 自带的；都不可用返回 (None, 原因)。"""
    try:
        import pymysql
        return pymysql, "已安装的 pymysql"
    except ImportError:
        pass
    vendor = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
    sys.path.insert(0, vendor)
    try:
        import pymysql
        return pymysql, "skill 自带的 pymysql"
    except Exception as e:  # Python 版本过低会是 SyntaxError，不只是 ImportError
        sys.path.remove(vendor)
        sys.modules.pop("pymysql", None)
        return None, "自带的 pymysql 无法加载（%s，需要 Python 3.9+）" % type(e).__name__


def ssl_kwargs(conf):
    mode = conf.get("SSL", "preferred")
    if mode == "disabled":
        return {"ssl_disabled": True}
    kw = {}
    if conf.get("SSL_CA"):
        kw["ssl_ca"] = conf["SSL_CA"]
        kw["ssl_verify_cert"] = True
    elif mode == "required":
        kw["ssl"] = {"verify_mode": False}  # 强制 TLS 但没有提供 CA 时不校验证书（测试环境自签证书常见）
    return kw  # preferred 且没有 CA：使用 pymysql 默认（优先 TLS，不支持则退回）


def run_pymysql(pymysql, conf, sql, max_rows, timeout_s):
    conn = pymysql.connect(host=conf["HOST"], port=conf["PORT"], user=conf["USER"],
                           password=conf["PASSWORD"], database=conf["NAME"],
                           connect_timeout=5, read_timeout=timeout_s, charset="utf8mb4",
                           **ssl_kwargs(conf))
    try:
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")  # 纵深防御：服务端也拒绝写
            cur.execute("SET SESSION MAX_EXECUTION_TIME=%d" % (timeout_s * 1000))
            cur.execute(sql)
            cols = [d[0] for d in (cur.description or [])]
            rows = list(cur.fetchmany(max_rows + 1))
            return cols, [list(r) for r in rows]
    finally:
        conn.close()


def run_cli(conf, sql, max_rows, timeout_s):
    env = dict(os.environ, MYSQL_PWD=conf["PASSWORD"])  # 密码走环境变量，不进命令行
    stmt = ("SET SESSION TRANSACTION READ ONLY; SET SESSION MAX_EXECUTION_TIME=%d; %s"
            % (timeout_s * 1000, sql.strip().rstrip(";") + ";"))
    cmd = ["mysql", "-h", conf["HOST"], "-P", str(conf["PORT"]), "-u", conf["USER"],
           "-D", conf["NAME"], "--batch", "--raw", "--connect-timeout=5"]
    mode = conf.get("SSL", "preferred")
    if mode == "disabled":
        cmd.append("--ssl-mode=DISABLED")
    elif mode == "required" or conf.get("SSL_CA"):
        cmd.append("--ssl-mode=VERIFY_CA" if conf.get("SSL_CA") else "--ssl-mode=REQUIRED")
        if conf.get("SSL_CA"):
            cmd.append("--ssl-ca=" + conf["SSL_CA"])
    cmd += ["-e", stmt]
    p = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=timeout_s + 5)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "mysql 执行失败")
    lines = p.stdout.splitlines()
    if not lines:
        return [], []
    cols = lines[0].split("\t")
    rows = [[None if v == "NULL" else v for v in ln.split("\t")] for ln in lines[1:max_rows + 2]]
    return cols, rows


def redact(text, conf):
    """错误信息里可能带出主机、账号、库名、密码，统一替换。"""
    for k in ("PASSWORD", "USER", "HOST", "NAME"):
        v = str(conf.get(k) or "")
        if len(v) >= 2:
            text = text.replace(v, "***")
    return text


def estimated_scan_rows(cols, rows):
    """从 EXPLAIN 结果取预估扫描行数的最大值；取不到返回 0。"""
    idx = next((i for i, c in enumerate(cols) if str(c).lower() == "rows"), None)
    if idx is None:
        return 0
    best = 0
    for r in rows:
        try:
            best = max(best, int(r[idx]))
        except (TypeError, ValueError):
            pass
    return best


def needs_scan_guard(sql):
    body = strip_literals_and_comments(sql).strip()
    m = re.match(r"[A-Za-z_]+", body)
    return bool(m) and m.group(0).upper() in ("SELECT", "WITH")


def render_md(cols, rows, truncated):
    if not cols:
        return "(无结果集)"
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join("NULL" if v is None else str(v).replace("|", "\\|") for v in r) + " |")
    out.append("")
    out.append("共 %d 行%s" % (len(rows), "（已截断，还有更多行）" if truncated else ""))
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="只读 SQL 查询")
    ap.add_argument("sql", help="单条 SELECT / WITH / SHOW / DESC / EXPLAIN 语句")
    ap.add_argument("--check", action="store_true", help="只校验，不连库")
    ap.add_argument("--alias", help="多库时的别名，对应配置段 [项目:db:别名] 或 SELFTEST_DB_<ALIAS>_* 变量")
    ap.add_argument("--project", help="手动指定项目名；默认自动识别")
    ap.add_argument("--max-rows", type=int, default=200)
    ap.add_argument("--max-scan-rows", type=int, default=100000,
                    help="EXPLAIN 预估扫描行数的上限，超过则拒绝执行；调大前必须先征得用户同意")
    ap.add_argument("--timeout", type=int, default=10, help="秒")
    ap.add_argument("--mask", default="", help="额外需要完全隐藏的列名，逗号分隔")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    reason = validate(a.sql)
    if reason:
        print("拒绝执行：" + reason, file=sys.stderr)
        return 2
    if a.check:
        print("校验通过")
        return 0

    try:
        c = selftest_config.resolve("db", a.alias, a.project)
    except selftest_config.ConfigError as e:
        print(str(e), file=sys.stderr)
        return 3
    conf = {"HOST": c["HOST"], "PORT": int(c["PORT"]), "USER": c["USER"],
            "PASSWORD": c["PASSWORD"], "NAME": c["NAME"], "SSL": c["SSL"], "SSL_CA": c["SSL_CA"]}

    pymysql, how = import_pymysql()
    if pymysql is None and not shutil.which("mysql"):
        print("缺少工具：%s；也没有 mysql 命令行。请升级到 Python 3.9+，或自行安装 pymysql / mysql 客户端，脚本不会自动安装。" % how,
              file=sys.stderr)
        return 3

    def execute(sql, max_rows):
        if pymysql is not None:
            return run_pymysql(pymysql, conf, sql, max_rows, a.timeout)
        return run_cli(conf, sql, max_rows, a.timeout)

    try:
        if needs_scan_guard(a.sql):
            ecols, erows = execute("EXPLAIN " + a.sql.strip().rstrip(";"), 100)
            est = estimated_scan_rows(ecols, erows)
            if est > a.max_scan_rows:
                print("拒绝执行：EXPLAIN 预估会扫描约 %d 行，超过上限 %d。请改用主键或带索引的业务键作为条件，"
                      "避免全表扫描。" % (est, a.max_scan_rows), file=sys.stderr)
                return 2
        cols, rows = execute(a.sql, a.max_rows)
    except Exception as e:  # 不回显连接信息
        msg = redact(str(e).splitlines()[0] if str(e) else "", conf)
        print("执行失败：%s%s" % (type(e).__name__, "：" + msg if msg else ""), file=sys.stderr)
        if "cryptography" in msg:
            print("提示：服务器要求 caching_sha2_password 完整认证，当前连接没有走 TLS。可以在配置里设置 ssl = required，"
                  "或自行安装 cryptography（pip3 install cryptography）。", file=sys.stderr)
        return 4

    truncated = len(rows) > a.max_rows
    rows = rows[:a.max_rows]
    extra = set(c.strip().lower() for c in a.mask.split(",") if c.strip())
    rows = [[mask_value(c, v, extra) for c, v in zip(cols, r)] for r in rows]
    if a.json:
        print(json.dumps({"columns": cols, "rows": rows, "truncated": truncated},
                         ensure_ascii=False, default=str))
    else:
        print(render_md(cols, rows, truncated))
    return 0


if __name__ == "__main__":
    sys.exit(main())
