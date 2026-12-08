#!/usr/bin/env python3
"""只读 Redis 查询，用标准库 socket 直接说 Redis 协议（RESP），不需要安装 redis-cli，命令白名单。

用法（只按确切的 key 查询，不支持任何遍历或模糊匹配）：
  ro_redis.py GET some:key
  ro_redis.py TTL some:key
  ro_redis.py --alias LOCK EXISTS some:key

允许的命令：GET TTL PTTL EXISTS TYPE STRLEN HGET HGETALL HLEN LLEN SCARD ZCARD
不提供 SCAN、KEYS 等遍历命令：它们会扫描整个 keyspace，不能用在共享的缓存实例上。需要确认某类 key 是否存在时，
由开发给出确切的 key 名（或按业务规则拼出 key）逐个查询。
保护措施：
  - GET 先用 STRLEN 检查，超过 1000000 字节拒绝读取；
  - HGETALL 先用 HLEN 检查，超过 100 个字段拒绝读取，改用 HGET 指定字段；
  - EXISTS 一次最多 10 个 key。
内部只额外发送 AUTH 和 SELECT 用于登录和选库。

连接信息来自统一配置文件（默认 ~/.selftest/config.ini，按项目自动识别）或环境变量，环境变量优先。
详见 selftest_config.py 的说明；查看当前用到哪份配置：python3 selftest_config.py --where
  --project NAME 手动指定项目；--alias X 选择别名缓存（配置段 [项目:redis:X] 或变量 SELFTEST_REDIS_X_*）
  端口默认 6379，库号默认 0；user 和 password 可选（Redis 6 ACL 账号建议用只读账号）。
  环境标识必须是 test 或 uat，否则拒绝连接。
暂不支持 TLS 和集群模式；遇到需要这些的 Redis，请整理成人工核对清单。

退出码：0 成功；2 拒绝；3 环境或配置缺失；4 执行失败。
"""
import argparse
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import selftest_config  # noqa: E402

ALLOWED = {"GET", "TTL", "PTTL", "EXISTS", "TYPE", "STRLEN", "HGET", "HGETALL", "HLEN",
           "LLEN", "SCARD", "ZCARD"}
MAX_VALUE_CHARS = 500
MAX_STRLEN = 1000000      # GET 允许读取的字符串上限（字节）
MAX_HASH_FIELDS = 100     # HGETALL 允许读取的字段数上限
MAX_EXISTS_KEYS = 10
# 每个命令允许的参数个数 (最少, 最多)
ARITY = {"GET": (1, 1), "TTL": (1, 1), "PTTL": (1, 1), "TYPE": (1, 1), "STRLEN": (1, 1),
         "HGET": (2, 2), "HGETALL": (1, 1), "HLEN": (1, 1), "LLEN": (1, 1), "SCARD": (1, 1),
         "ZCARD": (1, 1), "EXISTS": (1, MAX_EXISTS_KEYS)}


class RedisError(Exception):
    pass


class Conn(object):
    def __init__(self, host, port, timeout):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.settimeout(timeout)
        self.buf = b""

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass

    def _fill(self):
        d = self.sock.recv(65536)
        if not d:
            raise RedisError("连接被服务器关闭")
        self.buf += d

    def _line(self):
        while b"\r\n" not in self.buf:
            self._fill()
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def _bytes(self, n):
        while len(self.buf) < n + 2:
            self._fill()
        data, self.buf = self.buf[:n], self.buf[n + 2:]
        return data

    def _reply(self):
        line = self._line()
        t, rest = line[:1], line[1:]
        if t == b"+":
            return rest.decode("utf-8", "replace")
        if t == b"-":
            raise RedisError(rest.decode("utf-8", "replace"))
        if t == b":":
            return int(rest)
        if t == b"$":
            n = int(rest)
            return None if n < 0 else self._bytes(n)
        if t == b"*":
            n = int(rest)
            return None if n < 0 else [self._reply() for _ in range(n)]
        raise RedisError("无法识别的响应类型：%r" % t)

    def call(self, *args):
        out = [b"*%d\r\n" % len(args)]
        for a in args:
            b = a if isinstance(a, bytes) else str(a).encode("utf-8")
            out.append(b"$%d\r\n%s\r\n" % (len(b), b))
        self.sock.sendall(b"".join(out))
        return self._reply()


def fmt(v, out, depth=0):
    """把响应格式化成每行一项，和 redis-cli 的输出风格接近。"""
    if v is None:
        out.append("(nil)")
    elif isinstance(v, list):
        if not v:
            out.append("(empty)")
        for x in v:
            fmt(x, out, depth + 1)
    elif isinstance(v, bytes):
        out.append(v.decode("utf-8", "replace"))
    else:
        out.append(str(v))


def main():
    ap = argparse.ArgumentParser(description="只读 Redis 查询")
    ap.add_argument("cmd", help="命令名")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--alias")
    ap.add_argument("--project", help="手动指定项目名；默认自动识别")
    ap.add_argument("--timeout", type=int, default=10)
    a = ap.parse_args()

    cmd = a.cmd.upper()
    if cmd not in ALLOWED:
        print("拒绝执行：命令 %s 不在只读白名单内（%s）。不提供 SCAN、KEYS 等遍历命令，请给出确切的 key。"
              % (cmd, " ".join(sorted(ALLOWED))), file=sys.stderr)
        return 2
    lo, hi = ARITY[cmd]
    if not lo <= len(a.args) <= hi:
        print("拒绝执行：%s 需要 %s 个参数，当前 %d 个" % (cmd, str(lo) if lo == hi else "%d 到 %d" % (lo, hi), len(a.args)),
              file=sys.stderr)
        return 2

    try:
        c = selftest_config.resolve("redis", a.alias, a.project)
    except selftest_config.ConfigError as e:
        print(str(e), file=sys.stderr)
        return 3

    conn = None
    try:
        conn = Conn(c["HOST"], int(c["PORT"]), a.timeout)
        if c["PASSWORD"]:
            conn.call(*(["AUTH", c["USER"], c["PASSWORD"]] if c["USER"] else ["AUTH", c["PASSWORD"]]))
        if c["DB"] != "0":
            conn.call("SELECT", c["DB"])

        if cmd == "GET":
            n = conn.call("STRLEN", a.args[0])
            if n > MAX_STRLEN:
                print("拒绝执行：该 key 的值有 %d 字节，超过上限 %d。" % (n, MAX_STRLEN), file=sys.stderr)
                return 2
        elif cmd == "HGETALL":
            n = conn.call("HLEN", a.args[0])
            if n > MAX_HASH_FIELDS:
                print("拒绝执行：该 hash 有 %d 个字段，超过上限 %d。请改用 HGET 指定字段。" % (n, MAX_HASH_FIELDS),
                      file=sys.stderr)
                return 2
        lines = []
        fmt(conn.call(cmd, *a.args), lines)
        out = "\n".join(lines)
        if len(out) > MAX_VALUE_CHARS:
            out = out[:MAX_VALUE_CHARS] + "...（已截断，原长 %d 字符）" % len(out)
        print(out)
        return 0
    except (RedisError, OSError, ValueError) as e:
        msg = str(e)
        for k in ("PASSWORD", "USER", "HOST"):  # 报错里不回显连接信息
            if len(c[k] or "") >= 2:
                msg = msg.replace(c[k], "***")
        print("执行失败：%s：%s" % (type(e).__name__, msg), file=sys.stderr)
        return 4
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
