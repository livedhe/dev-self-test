#!/usr/bin/env python3
"""解析 JaCoCo 的 jacoco.xml，给出分支覆盖证据，用来核对「分支映射表」。只用标准库。

用法：
  jacoco_branches.py --class OrderService                      按类名子串过滤，输出方法级分支计数和未全覆盖的行
  jacoco_branches.py --class OrderService --at OrderService:42 --at OrderService:47
                                                               核对映射表里写的具体行
  jacoco_branches.py --xml path/to/jacoco.xml --class Foo      指定报告；不指定时在当前目录下查找最新的 jacoco.xml

--at 的状态：
  全部覆盖      该行的分支两边都被执行
  部分覆盖      有分支未被执行（缺哪个分支，需要看源码判断）
  未执行        该行没有被执行
  无分支        该行有代码但没有分支指令
  不在报告中    非可执行行，或该类不在本次报告里

不报告覆盖率百分比，只报告覆盖和未覆盖的分支数。
"""
import argparse
import glob
import os
import sys
import xml.etree.ElementTree as ET


def find_xml():
    c = [p for p in glob.glob("**/target/site/jacoco/jacoco.xml", recursive=True)]
    c += glob.glob("**/build/reports/jacoco/**/*.xml", recursive=True)
    return max(c, key=os.path.getmtime) if c else None


def counter(node, kind):
    for c in node.findall("counter"):
        if c.get("type") == kind:
            return int(c.get("missed")), int(c.get("covered"))
    return 0, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--xml")
    ap.add_argument("--class", dest="classes", action="append", default=[],
                    help="类名子串，可重复；不给则输出全部")
    ap.add_argument("--at", action="append", default=[], help="Class:line，可重复")
    ap.add_argument("--only-missed", action="store_true", help="方法表只显示有未覆盖分支的方法")
    a = ap.parse_args()

    path = a.xml or find_xml()
    if not path or not os.path.exists(path):
        print("找不到 jacoco.xml。先用命令行方式跑一遍带 JaCoCo 的测试（见 reference/coverage.md）。", file=sys.stderr)
        return 3
    root = ET.parse(path).getroot()

    def want(name):
        return not a.classes or any(s in name for s in a.classes)

    # 方法级分支计数
    print("报告：%s\n" % path)
    print("### 方法级分支计数\n")
    print("| 类 | 方法 | 未覆盖 | 已覆盖 |")
    print("|---|---|---|---|")
    shown = 0
    for pkg in root.iter("package"):
        for cls in pkg.findall("class"):
            name = cls.get("name", "").replace("/", ".")
            if not want(name):
                continue
            for m in cls.findall("method"):
                miss, cov = counter(m, "BRANCH")
                if miss + cov == 0 or (a.only_missed and miss == 0):
                    continue
                print("| %s | %s | %d | %d |" % (name, m.get("name"), miss, cov))
                shown += 1
    if shown == 0:
        print("| （无匹配的含分支方法） | | | |")

    # 行级：未全覆盖的分支行
    lines = {}  # (simple source name) -> {nr: (mi, ci, mb, cb)}
    for pkg in root.iter("package"):
        for sf in pkg.findall("sourcefile"):
            pkg_name = pkg.get("name", "").replace("/", ".")
            full = "%s.%s" % (pkg_name, sf.get("name"))
            d = {}
            for ln in sf.findall("line"):
                d[int(ln.get("nr"))] = tuple(int(ln.get(k)) for k in ("mi", "ci", "mb", "cb"))
            lines[full] = d

    print("\n### 分支未全覆盖的行\n")
    print("| 源文件 | 行 | 状态 | 未覆盖/已覆盖分支 |")
    print("|---|---|---|---|")
    n = 0
    for full, d in sorted(lines.items()):
        if not want(full):
            continue
        for nr in sorted(d):
            mi, ci, mb, cb = d[nr]
            if mb > 0:
                print("| %s | %d | %s | %d / %d |" % (full, nr, "未执行" if ci == 0 else "部分覆盖", mb, cb))
                n += 1
    if n == 0:
        print("| （无） | | | |")

    if a.at:
        print("\n### 映射表核对\n")
        print("| 位置 | 状态 | 未覆盖/已覆盖分支 |")
        print("|---|---|---|")
        for spec in a.at:
            cls, _, nr = spec.rpartition(":")
            if not cls or not nr.isdigit():
                print("| %s | 格式应为 Class:line | |" % spec)
                continue
            nr = int(nr)
            hits = [d for full, d in lines.items() if full.endswith("." + cls + ".java") or full.endswith("." + cls)]
            rec = next((d[nr] for d in hits if nr in d), None)
            if rec is None:
                print("| %s | 不在报告中 | |" % spec)
                continue
            mi, ci, mb, cb = rec
            if mb + cb == 0:
                status = "无分支" if ci > 0 else "未执行"
            elif ci == 0:
                status = "未执行"
            elif mb == 0:
                status = "全部覆盖"
            else:
                status = "部分覆盖"
            print("| %s | %s | %d / %d |" % (spec, status, mb, cb))
    return 0


if __name__ == "__main__":
    sys.exit(main())
