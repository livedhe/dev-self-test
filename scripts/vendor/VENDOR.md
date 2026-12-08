# 第三方代码说明

| 项 | 内容 |
|---|---|
| 名称 | PyMySQL（纯 Python 的 MySQL 客户端） |
| 版本 | 1.2.4 |
| 许可证 | MIT，许可证全文见 `pymysql/LICENSE`，分发时必须保留 |
| 来源 | https://pypi.org/project/PyMySQL/ ，文件 `pymysql-1.2.4-py3-none-any.whl` |
| wheel 的 SHA-256 | `e169bed906168fffd0088925f45b3df024c2775c6fd128da0df773d47c458840` |
| 运行要求 | Python 3.9 及以上；没有其他依赖 |
| 修改 | 无，原样放入 |

## 用途

`ro_sql.py` 用它连接 MySQL，使用者不需要自己安装 pymysql 或 mysql 命令行。

## 认证与 TLS

- `mysql_native_password` 无需额外依赖。
- MySQL 8 默认的 `caching_sha2_password`：服务器已缓存该账号时无需额外依赖；需要完整认证时，要么走 TLS，要么安装 `cryptography`。
- 本版本默认尝试 TLS，服务器不支持时退回明文。`ro_sql.py` 的配置项 `ssl = required` 可以强制 TLS，`ssl = disabled` 关闭。

## 升级

1. 从 PyPI 下载新版 wheel，解压得到 `pymysql/` 目录。
2. 替换 `vendor/pymysql/`，并保留其中的 `LICENSE`。
3. 更新本文件的版本和 SHA-256。
4. 用测试库重新验证连接。TLS 的默认行为在不同版本之间可能不同。
