# 会话交接与最新状态（2026-12-03 02:46 +08:00）

## 0. 仓库与铁律
- **工作区 / 分支**：`D:\oss-labs\httpx`，分支 `ai-lab/httpx-hardening`（基于 `encode/httpx@e347fb5`，HTTPX `0.29.0`；含 Wave 24–39 本地共领先上游 **301 commits**，领先 `github/ai-lab/httpx-hardening` 34 commits，全量离线回归 **`5,041 passed, 1 skipped, 0 failed`**，本地独立 `upstream/*` PR 分支达到 **88/88 严格零重叠且全部 `APPROVE`**）。
- **硬约束**：
  1. **只做本地提交，严禁 `git push`**（用户多次明确确认：GitHub 登录修复前，`ai-lab/httpx-hardening`、全部 `upstream/*` 以及 `origin` 均严禁推送）。
  2. **严禁修改 `httpcore` 或 `venv/`**（上游 `httpcore` 问题统一写入 `HOURLY_BRIEF.md` Section 6F）。
  3. **子代理模型与长期复用（2026-12-02 更新）**：派子代理一律使用 `Model: "inherit"`；遵循最新 `D:\oss-labs\SUBAGENT_POLICY.md`，**严禁按运行时间或里程碑更换子代理**，同角色多轮长期复用攒深度上下文，仅在「上下文明显吃紧/忘事」「连续两轮零产出卡死」「彻底换赛道」三种情况下才先写交接再换。**严禁在只读子代理正在读取工作区时执行 `git checkout`**。
  4. **单提交门禁**：RED 先行复现 → 修复（Sync/Async 1:1 对等，性能改动必须提供空闲 CPU 实测前后对比）→ `ruff format --check` + `ruff check` + `mypy --strict httpx <new_test>`（`httpx/` 保持 `5 typed / 0 bare # type: ignore`，`_models.py`/`_auth.py` 0 裸 `assert`）→ 修改行与新增 lab 测试 **100% 语句+分支覆盖** → 独立只读 `research` 子代理 `VERDICT: APPROVE` → 全量离线单进程 `pytest`（`-m "not network" -k "not test_download and not (test_timeouts and test_write_timeout)"`）→ 清理 `test`/`.coverage` → 本地提交。
- **当前常驻子代理与心跳**：
  - 当前常驻只读评审员（`research`，`Model: inherit`）：**`7a97d618-2c5f-436b-a615-0dab6bdcc853`**（已审过 `PR-50C`..`PR-64C` 及全部 `upstream/*` `#34..#88` + 修订分支，Wave 39 精准拦截 `PR-64A` `_AlwaysEq` 与重复分支 `#88` 重叠 — **持续长期复用**）。
  - 当前常驻性能与上游分析师（`research`，`Model: inherit`）：**`30e37cb1-dc9a-4f9d-baac-a0e55524f34a`**（Wave 35–40 连续六轮零误报挖出高价值真 bug — **持续长期复用**）。
  - 15 分钟静默心跳：**`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-6315`**（`*/15 * * * *`，`IsDaemon: true`，活跃中）。

## 1. Wave 39 全部完成（`PR-64A..C` 达 5,041 测试 + `#85..#88` & 修订 `#73`/`#78` 达 88/88 零重叠独立分支）
- **Wave 39 Part A（`PR-64A..C`，`5,041 passed / 1 skipped / 0 failed`）**：
  - `0cafa7e` **`PR-64A`**：`Cookies.set()` 前置精确 `str` 快路径守卫并拒收 `domain`/`path` 中的 ASCII 控制符、空白与分号，封堵 `MozillaCookieJar.save()` 换行/制表符注入（`7a97d618` v2 `APPROVE`，`5,022 passed`）。
  - `ffe176b` **`PR-64B`**：`_AsyncIOStream.read`/`write`（协/逆变扩宽至 `bytes | bytearray | memoryview`）与 `_AsyncIONetworkBackend.connect_tcp` 前置拒收 `bool`/非 `int`/非 bytes-like（`7a97d618` 首轮 `APPROVE`，`5,038 passed`）。
  - `cdeeb4f` **`PR-64C`**：`httpx/_main.py:546` 改为 `content is not None`，修复 `--content ""` 误发 `GET` 而非 `POST`（`7a97d618` 首轮 `APPROVE`，**`5,041 passed / 1 skipped / 0 failed`**）。
- **Wave 39 Part B（`#85..#88` + 修订 `#73`/`#78`，总计 88/88 严格零重叠独立 `upstream/*` 分支，`PATCH_CRLF_COUNT=0`）**：
  - `#85` `upstream/fix-cookies-set-domain-path-injection` (`2f368d4`, `26 passed`)
  - `#86` `upstream/fix-transport-local-address-validation` (`6e0c19a`, `33 passed`)
  - `#87` `upstream/fix-content-type-charset-rfc2231` (`d995f22`, `115 passed`)
  - `#88` `upstream/fix-async-mismatched-sync-response-cleanup` (`e22a6c0`, `89 passed`)
  - 修订 `#73` `upstream/fix-headers-encoding-update-and-multibyte-keys` (`f270e5b`, `83 passed`, 合入 `PR-40D`)
  - 修订 `#78` `upstream/fix-cli-security-and-input-hardening` (`254a351`, `12 passed, 1 deselected`, 合入 `PR-64C`)
- **Wave 40 自动启动（严格本地提交）**：Part A `PR-65A`（`BaseClient._redirect_url` 剥离 HTTP OWS `" \t"`）、`PR-65B`（`_AsyncIONetworkBackend` `host`/`local_address`/`path` 前置 `str` 校验）、`PR-65C`（`Cookies.get`/`delete`/`clear` `path` `TypeError` 对称校验）；Part B `#89..#93`。

## 1A. Wave 38 全部完成（`PR-63A..C` 突破 5,002 测试里程碑 + `#80..#84` & 修订 `#2` 达 84/84 独立分支里程碑）
- **Wave 38 Part A（`PR-63A..C`，`5,002 passed / 1 skipped / 0 failed`）**：
  - `d043716` **`PR-63A`**：禁止 `[...]` 中出现 `@`，在 `_split_netloc`/`host=`/`port=` 前置拒收 `@`，并在 `encode_host`/`_encode_punycode_host` 用 `_scrub_host_for_error` 脱敏防明文密码泄露（`788 passed`，`7a97d618` 首轮 `APPROVE`，`4,946 passed`）。
  - `18e8f29` **`PR-63B`**：`MultipartStream.__init__` 实施 RFC 2046 §5.1.1 70 字节上限与 RFC 9110 §5.6.2 77 字节 `tchar` 字符集（拒全部 17 个 HTTP 分隔符），同步收紧 `test_pr33d` 旧等价断言（`267 passed`，`7a97d618` v2 `APPROVE`，`4,980 passed`）。
  - `d42430c` **`PR-63C`**：`_AsyncIOStream.start_tls` 在置 `proto.is_tls = True` 前对 `str`/`bytes` 统一拦截前导点与 NUL 字节并关闭流抛 `ValueError`（`41 passed`，`7a97d618` 首轮 `APPROVE`，**`5,002 passed / 1 skipped / 0 failed`**）。
- **Wave 38 Part B（`#80..#84` + 修订 `#2`，6/6 首轮 `APPROVE`，总计 84/84 独立 `upstream/*` 分支，`PATCH_CRLF_COUNT=0`）**：
  - `#80` `upstream/fix-digest-auth-target-extension` (`7879a33`, `90 passed, 1 skipped`, `PR-44R`)
  - `#81` `upstream/fix-cookie-relative-path-default-fallback` (`494443c`, `26 passed`, `PR-44S`)
  - `#82` `upstream/fix-client-merge-url-query-and-fragment` (`cb3c940`, `103 passed`, `PR-44U` + query/fragment)
  - `#83` `upstream/fix-rfc8288-link-header-parser` (`a8190d5`, `107 passed`, `PR-13` + `e85f8eb`)
  - `#84` `upstream/fix-url-component-credential-scrubbing` (`df966f9`, `654 passed`, `PR-63A`)
  - 修订 `#2` `upstream/harden-multipart-headers` (`2d120db`, `109 passed`, 合入 `PR-63B`)
- **Wave 39 自动启动（严格本地提交）**：正由 `30e37cb1` 在 `d42430c` 上限时侦察 `PR-64A..C`（3 个实测漏洞）与 `#85..#89` 独立上游候选。

## 1A. Wave 36–37 全部完成（`PR-61A..C`、`PR-62A..C` + `#70..#79` 达 79/79 独立分支里程碑）
- **Wave 36 Part A（`PR-61A..C`）**：`f9ea9ee`（`_extract_cookies_ordered_stdlib` 封堵 `Set-Cookie2`/原生 `CookieJar` 线序绕过）、`e689f02`（`MultiDecoder.decode`/`flush` 迭代展平 + DFS 环检测）、`3d07013`（`NetRCAuth` 跳过无主机/仅点号 URL 的 `.netrc` `default` 凭据）；Part B `#70..#74` + `#8`/`#38`/`#46`/`#53`/`#54` **10/10 `APPROVE`**（`74/74`）。
- **Wave 37 Part A（`PR-62A..C`，`4,926 passed / 1 skipped / 0 failed`）**：
  - `7943370` **`PR-62A`**：收紧 `AUTHORITY_REGEX` `port=r"[^@\[\]]*"` + `_HOSTPORT_REGEX` + `_mask_authority_credentials()` + `rpartition("@")`，根治畸形 authority 在 `URL`/`Proxy`/Sync&Async 重定向 `RemoteProtocolError` 泄露明文密码（`728 passed`，`7a97d618` 首轮 `APPROVE`）。
  - `23c838e` **`PR-62B`**：`_validate_header_encoding(encoding: object) -> str`（拒非 `str`/未知/非文本/`undefined`/`punycode`/`idna`/NUL 并归一不可哈希 `str` 子类）前置校验 `Headers.__init__` 与 `Headers.encoding.setter`（`101 passed`，`7a97d618` v2 `APPROVE`）。
  - `3997001` **`PR-62C`**：`Response.iter_raw`/`aiter_raw` 首行补齐 `_validate_chunk_size(chunk_size)` 实现 6 迭代器 100% Sync/Async 对等（`118 passed`，`7a97d618` 首轮 `APPROVE`）。
  - *（契约保留）* `PR-62D` 故意跳过：`URL(..., port=bool)` 保持 `InvalidURL` 契约（由 `test_pr1`/`test_pr44j`/`#67` 锁定）。
- **Wave 37 Part B（`#75..#79` + 3 处安全/校验 fold，8/8 首轮 `APPROVE`，总计 79/79 独立 `upstream/*` 分支，`PATCH_CRLF_COUNT=0`）**：
  - `#75` `upstream/fix-netrc-auth-host-normalization-and-guards` (`b942df3`, `81 passed, 1 skipped`)
  - `#76` `upstream/fix-proxy-ssl-context-and-auth-dedup` (`910a06d`, `136 passed, 3 deselected`)
  - `#77` `upstream/fix-wsgi-chunk-validation-and-snapshotting` (`b347457`, `14 passed`)
  - `#78` `upstream/fix-cli-security-and-input-hardening` (`20fd86c`, `12 passed, 1 deselected`)
  - `#79` `upstream/fix-transport-post-pool-response-cleanup` (`e48dbbf`, `90 passed`, `test_client.py` 100%)
  - 修订 `#3` `upstream/harden-redirect-and-url-parsing` (`f70a790`, `729 passed`, 合入 `PR-62A`)
  - 修订 `#62` `upstream/fix-url-host-delimiters-and-cl-te-exclusion` (`f4d276d`, `674 passed`, 合入 `PR-62A` 反斜杠掩码)
  - 修订 `#73` `upstream/fix-headers-encoding-update-and-multibyte-keys` (`af8ff4d`, `79 passed`, 合入 `PR-62B`)
- **Wave 38 自动启动（严格本地提交）**：正由 `30e37cb1` 在 `3997001` 上限时侦察 `PR-63A..C`（3 个实测漏洞）与 `#80..#84` 独立上游候选。

## 1A. Wave 35 全部完成（`PR-60A..PR-60C` 深度审计修复 + 新增 `#65..#69` 达 69 分支里程碑）
- `470891e` **`PR-60A`**：`_try_extract_strict_cookies()` 单列线序 `ops` 与 `_StrictCookieJar.extract_cookies()` 顺序回放根治同响应 `Set-Cookie` 先设后删复活，并清理空嵌套路径/域名桶与重置 `_next_expiry`（`12 failed → 37 passed`，310 个 cookie/redirect 全绿，`124/124 + 8/8 = 100%`，`7a97d618` 首轮 `APPROVE`，`4,810 passed`）。
- `98c7cb2` **`PR-60B`**：`AsyncClient` 全路径（`_aclose_async_request_stream`、`_aclose_async_content_on_error` 含挂起同步生成器、`_send_handling_auth`、`_send_handling_redirects`）关闭错配 `SyncByteStream` 且保持双协议 `ByteStream` 单次关闭与 `PR-30A`/`PR-35F` 底层传输层极性守卫对称；同步加固 `test_pr21b`/`test_pr23c`/`test_pr35b` 3 处旧断言（`4 failed → 89 passed`，`110/110 + 4/4 = 100%`，`7a97d618` v2 `APPROVE`，`4,814 passed`）。
- `032f0be` **`PR-60C`**：`Response.encoding` 与 `_is_known_encoding()` 前置 `isinstance(..., str)` 守卫，修复可调用 `default_encoding` 返回非 `str`/不可哈希对象时触发 `TypeError`（`8 failed → 120 passed`，`35/35 = 100%`，`7a97d618` 首轮 `APPROVE`，**`4,828 passed / 1 skipped / 0 failed`**）。
- **新增 5 个本地 `upstream/*` 独立 PR 分支（`#65..#69`，基于 `e347fb5`，全过 `ruff` + `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` `5/5` `APPROVE`，总数 `64 → 69`，0 CRLF）**：
  - `#65` `upstream/fix-oneshot-and-nonseekable-stream-replay` (`de24a6e`, `84 passed, 1 deselected`, 含 Windows `os.pipe()` `S_ISREG` 守卫)
  - `#66` `upstream/fix-sni-hostname-validation-parity` (`b1e4d44`, `121 passed`)
  - `#67` `upstream/fix-url-conflicting-kwargs-and-colon-smuggling` (`0df676e`, `665 passed`, `_urlparse.py` 100%)
  - `#68` `upstream/fix-asgi-upload-errors-and-chunk-validation` (`c88578b`, `50 passed`, `asgi.py` 96/96)
  - `#69` `upstream/fix-cookies-and-headers-mapping-equality` (`67b107c`, `62 passed`, 含 `bytearray`/`memoryview` `Headers.__eq__` 守卫)
- **Wave 36 自动启动（严格本地提交）**：
  - Part A（`PR-61A..PR-61C`）：逐项 RED-first 修复 `30e37cb1` 实锤的 3 个真 bug（`PR-61A` 堵死同响应 `Set-Cookie` 线序在含 `Set-Cookie2`/`rfc2965=True`/原生 `CookieJar()` 下的 3 处绕过；`PR-61B` `MultiDecoder.decode()`/`flush()` 改用迭代 `_flatten_multi_children` 根治 `RecursionError` DoS；`PR-61C` `NetRCAuth` 对无主机/相对 URL 跳过 `.netrc` `default` 凭据）。
  - Part B（`#70..#74` + 合入 `#38`/`#46`/`#53`/`#54`）：冲击 **74 个独立 `upstream/*` PR 分支** 里程碑。

## 1A. Wave 34 全部完成（`PR-59A..PR-59B` 热路径加速 + 3 轮环回回归 + 新增 `#60..#64` & 修订 `#38`/`#53` 达 64 分支里程碑）
- `a23c554` **`PR-59A`**：`encode_urlencoded_data` 单遍守卫快路径（`1.59–2.24×`，Sync/Async `POST(data=...)` `1.17–1.43×`，5/5 轮完胜，`66/66 + 10/10 = 100%`，`7a97d618` 首轮 `APPROVE`，`4,789 passed`）。
- `27706ca` **`PR-59B`**：`Cookies(dict/Mapping/list)`、`_scope_cookies_for_url`、`Cookies.set()` 位置构造 `_make_fast_cookie()`、单锁 `set_cookie()` 及惰性线程安全 `@property _extracting_host`（3/3 独立 worktree 交替 A/B 完胜 **`1.89–2.76×`**，27 套 cookie/redirect 测试 `294 passed`，`7a97d618` v2 `APPROVE`，**`4,794 passed / 1 skipped / 0 failed`**）；3 轮 `bench_e2e_loopback.py` 实测零退化。
- **新增 5 个本地 `upstream/*` 独立 PR 分支（`#60..#64`）并修订 `#38`/`#53`（基于 `e347fb5`，全过 `ruff` + `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` `7/7` 首轮 `APPROVE`，总数 `59 → 64`，0 CRLF）**：
  - `#60` `upstream/fix-headers-validation-and-mapping-contract` (`591f1de`, `46 passed`, `PR-53A`)
  - `#61` `upstream/fix-multipart-and-content-validation` (`bab571b`, `100 passed, 1 deselected`, `PR-51C`)
  - `#62` `upstream/fix-url-host-delimiters-and-cl-te-exclusion` (`6349927`, `251 passed`, `_urlparse.py` 100%, `PR-44A`+`PR-23A`)
  - `#63` `upstream/fix-wsgi-header-spoofing-and-chunked-content-length` (`4f837af`, `14 passed`, `wsgi.py` 100%, 请求侧 `PR-44G`)
  - `#64` `upstream/fix-runtime-timeout-parity` (`b0062d9`, `91 passed, 7 deselected`, `PR-37A`+`PR-42B`+`PR-43F`+`PR-58X4`)
  - 修订 `#38` `upstream/fix-cookies-type-and-presend-stream-cleanup` (`753a96c`, `45 passed`, 合入 `PR-58X1`)
  - 修订 `#53` `upstream/fix-stream-mount-auth-leaks-and-shielding` (`b63a55c`, `201 passed`, 合入 `PR-58X2`)
- **Wave 35 自动启动（严格本地提交）**：
  - Part A（`PR-60A..PR-60C`）：逐项 RED-first 修复 `30e37cb1` 审计实锤的 4 个真 bug（`PR-60A` 同响应 `Set-Cookie` 先设后删顺序反转复活与空嵌套字典泄漏；`PR-60B` `AsyncClient`/ASGI/`AsyncHTTPTransport` 错配 `SyncByteStream` 与挂起同步生成器泄漏；`PR-60C` 可调用 `default_encoding` 返回非 `str` 触发 `TypeError`）。
  - Part B（`#65..#69`）：基于 `origin/master@e347fb5` 切分 5 个零重叠独立 PR 分支。

## 1A. Wave 33 全部完成（`PR-58A..PR-58D` + `PR-58X1..X4` 审计修复 + 3 轮环回回归 + 新增 `#55..#59` 达 59 分支里程碑）
- **抽查与 4 类只读安全审计（`21738dcb`）**：交付 `95158a8`/`d8bbe79`/`5228275` 独立 worktree 改前 RED → 改后 GREEN 实证；4 类只读审计确认跨域重定向凭据/Cookie 泄露 **0 真问题**，挖出 4 处流清理/同步异步一致性真 bug 并逐一 RED-first 本地提交修复（`PR-58X1..X4`）。
- `d8bbe79` **`PR-58A`**：`Cookies._try_extract_strict_cookies()` 守卫快路径（含 `_STDLIB_HTTP2TIME` `Expires=`、共享 `_is_blocked_by_secure_cookie()`、`_COOKIES_COMPAT_REQUEST`/`_COOKIES_COMPAT_RESPONSE` 模块常量防 monkeypatch/子类绕过；3,472 组模糊对比 0 差），`extract_cookies` **`3.50–4.84×`**，Sync/Async E2E **`2.05–2.56×`**（`4,758 passed`）。
- `5335239` **`PR-58X1`**：6 处发送前异常处理关闭非 `Mapping` `data=` 流/挂起生成器（`4,761 passed`）。
- `f657f7c` **`PR-58X2`**：`AsyncClient._send_single_request` 抛 `RuntimeError` 前关闭错配 `SyncByteStream`（保持底层传输层 `PR-30A`/`PR-35F` 极性守卫对称）（`4,763 passed`）。
- `f779ccb` **`PR-58X3`**：Sync/Async `_send_handling_auth` 快照 `initial_stream`，关闭 `auth_flow` 替换流（`4,765 passed`）。
- `c7806ca` **`PR-58X4`**：`HTTPTransport.handle_request` 传 `clamp_negative=True` 对齐负超时钳制与 `PoolTimeout`（`4,769 passed`）。
- `eb1f221` **`PR-58B`**：`build_request` `Request.__new__` 快路径扩展至 `content`/`data`/`json`、dict 优先 `Headers.update()`（`2.32×`）、`_try_set_strict_cookie_header()` `bucket_ip` 提升，并清除 `httpx/` 剩余全部 25 处 `isinstance(..., typing.*)`（**0 残留**）；`POST json/data` **`1.76–2.63×`**，5-cookie GET **`2.12–2.31×`**（`4,774 passed`）。
- `a8fd0ed` **`PR-58C`**：放弃 `ContextVar` 改用受守卫的直接内部 `_aclose_unshielded()` 跳接（根除 `7a97d618` 指出的 Repro 3A 子任务继承与 Repro 3B 内层取消域缺陷），`Response.aclose()` **`7.62 → 4.56 us` (`1.67×` / `-40.2%`)**；外加 `has_proxy_auth` 与传输层 URL 原始字段单遍提取（stub **`1.13–1.20×`**，`4,782 passed`）；3 轮 `bench_e2e_loopback.py` 零退化。
- `ebe8aa5` **`PR-58D`**：移植 `#58` 时顺手发现并修复主分支 `PR-57B` 真 bug——`Response._stream_eof`（不入 pickle，仅正常流耗尽置 `True`）避免正常 EOF 后 `decoder.flush()` 多行输出误报 `StreamClosed`，并补齐 `iter_raw`/`aiter_raw` `chunker.flush()` 后关闭续读抛 `StreamClosed`（**`4,785 passed`**）。
- **新增 5 个本地 `upstream/*` 独立 PR 分支（`#55..#59`，基于 `e347fb5`，全过 `ruff` + `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` `5/5` 首轮 `APPROVE`，总数 `54 → 59`，0 CRLF）**：
  - `#55` `upstream/fix-url-password-scrubbing` (`cd20c36`, `326 passed`)
  - `#56` `upstream/fix-sslkeylogfile-and-proxy-trust-env` (`e96a2ba`, `99 passed`, `_config.py` 100%)
  - `#57` `upstream/fix-urlpattern-and-noproxy-spoofing` (`39dcacc`, `150 passed`, `_utils.py` 0 partial)
  - `#58` `upstream/fix-streaming-resume-after-close` (`acf87e9`, `111 passed`)
  - `#59` `upstream/fix-digest-auth-concurrency-and-redirect-isolation` (`120aeaf`, `123 passed, 1 skipped`, `_auth.py` 100%)

## 1B. Wave 32 全部完成（`PR-57A..PR-57F` + 3 轮环回回归 + 修订 `#47` & 新增 `#51..#54` 达 54 分支里程碑）
- `7843660` **`PR-57A`**：`DigestAuth.auth_flow` 并发/延迟 401 下 `nc` 严格单调递增与 `-sess` `session_cnonce` 稳定复用（`4,737 passed`）。
- `5228275` **`PR-57B`**：8 个 Sync/Async 流式 `Response` 迭代器在外部 `close()`/`aclose()` 后继续迭代统一抛 `StreamClosed`（`4,740 passed`）。
- `a4e626a` **`PR-57C`**：`_AsyncIOStream.start_tls()` 检查 `proto.closed_locally` 防并发 `aclose()` 泄漏同时保留 TLS 1.2 对端立即 `close_notify` EOF；`FileField.get_length()`/`_rewind_for_read()` 对已关闭 `io.BytesIO` 对齐 `PR-53D` 契约（`4,742 passed`）。
- `9fd92c3` **`PR-57D`**：`LineDecoder` 改用 32 KiB 分窗 C 速 `str.splitlines()`（删 `import re`/`_LINE_BREAK_RE`，净减 31 行），`iter_lines`/`aiter_lines` 提速 **4.0–20.3×** 且 4.4 MiB 早停峰值仅 `166.5–166.8 KiB`（`4,746 passed`）。
- `95158a8` **`PR-57E`**：`_StrictCookieJar._next_expiry` + 单遍 `clear_expired_cookies()` + 守卫版 `Cookies._try_set_strict_cookie_header()` + 零 `urlparse` `_CookieCompatRequest`，`set_cookie_header(3ck)` **`80.74 → 12.79 us` (`6.31×`)**，Sync/Async 3-cookie GET **`2.29× / 2.50×`**（`4,749 passed`）。
- `c679636` **`PR-57F`**（本地提交，未 push）：`Headers._update_ascii_dict()`（`2.37–2.42×`）、`URL._copy_with_query()`/`copy_with(params=dict)`（`3.69–4.16×`）、`BaseClient.build_request` 守卫零双拷（`2.31–2.74×`）、Sync/Async GET **`1.55–2.46×`**，与 `PR-57E` 叠加 3-cookie E2E 提速 **`3.06× / 3.16×`**（**`4,752 passed`**）；3 轮 `bench_e2e_loopback.py` 实测零退化。
- **修订 `#47` 并新增 `#51..#54` 本地 `upstream/*` 独立 PR 分支（基于 `e347fb5`，全过 `ruff` + `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` `APPROVE`，总数 `50 → 54`，0 CRLF）**：
  - 修订 `#47` `upstream/fix-lazy-raw-text-line-streaming` (`011ce15`, `149 passed`, `_decoders.py` 100%)
  - `#51` `upstream/fix-outbound-and-proxy-header-smuggling` (`05e7761`, `184 passed`, `_config.py` 100%)
  - `#52` `upstream/fix-domainless-cookie-exfiltration-and-crlf` (`4030eab`, `88 passed`, `_api.py` 100%)
  - `#53` `upstream/fix-stream-mount-auth-leaks-and-shielding` (`b6e48c4`, `278 passed, 1 skipped`, `_transports/base.py` 100%)
  - `#54` `upstream/fix-compressed-eof-adler32-and-text-codecs` (`bf8aa9c`, `148 passed`, `_decoders.py` 100%)

## 2. Wave 31 全部完成（`PR-56A..PR-56C` + 更新 `#46` & 新增 `#47..#50` 达 50 分支里程碑，8/8 首轮 `APPROVE`）
- `c24f212` **`PR-56A`**：`MultiDecoder._iter_decode`/`_iter_flush` 改写为 O(1) 调用栈迭代管线（`_flatten_multi_children` + `_iter_pipeline`）并折叠 `Response._get_content_decoder` 中无操作 `"identity"`，根治 1,500 层深 `Content-Encoding` 链远程 `RecursionError` DoS；新增 `_bound_decode_limit`（上限 256 KiB）修复 11 字节 zstd 在 `chunk_size=100MB` 下的 `95.4 MB → 258 KB` 内存膨胀与全编解码 `chunk_size=10**20` `OverflowError`（`4,720 passed`）。
- `9f4cbcd` **`PR-56B`**：`iter_raw`/`aiter_raw`、`iter_text`/`aiter_text`、`iter_lines`/`aiter_lines` 全部改为真惰性流式切片与零拷贝 `re.finditer` 断行（经全部 `1,114,112` Unicode 码位与 500 组随机切块模糊比对 `str.splitlines()` 100% 一致，4 MiB 早停峰值 `47–60 MB → < 1–5 MB`）（`4,727 passed`）。
- `4623c3a` **`PR-56C`**：Sync/Async `_send_single_request` 前置校验 `isinstance(response, Response)`（关闭未等待协程与 `request.stream` 并抛 `TypeError`）；Sync/Async `Client.send` 将 `self._state = ClientState.OPENED` 后移至前置校验之后，修复校验失败破坏后续 `with client:`/`async with client:`（**`4,733 passed`**）。
- **更新 `#46` 并新增 `#47..#50` 本地 `upstream/*` 独立 PR 分支（基于 `e347fb5`，全过 `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` 首轮 `APPROVE`，总数 `46 → 50`，0 CRLF）**：
  - 更新 `#46` `upstream/fix-bounded-streaming-decompression` (`51787bc`, `170 passed`, `_decoders.py` 100%)
  - `#47` `upstream/fix-lazy-raw-text-line-streaming` (`356bde3`, `149 passed`, `_decoders.py` 100%)
  - `#48` `upstream/fix-early-reject-upload-stream-cleanup` (`9a16fc0`, `133 passed`)
  - `#49` `upstream/fix-asgi-wsgi-response-header-validation` (`c8544e9`, `39 passed`, `wsgi.py` 100%)
  - `#50` `upstream/fix-transport-return-and-client-state` (`0a683d7`, `90 passed`)

## 2. Wave 30 全部完成（`PR-55A..PR-55C` + 3 轮环回回归 + 3 个新本地 `upstream/*` PR 分支 `#44..#46`，6/6 首轮 `APPROVE`）
- `c7b44df` **`PR-55A`**：`_normalize_timeout_extension` 安全剥离 `extensions={"timeout": None}`（防 `httpcore` `AttributeError`，不改写调用方 dict）并拒非 `Mapping`；`_normalize_request_extensions` 严格校验纯/方括号 IPv6（无 scope ID）或 IDNA 后纯 ASCII SNI 主机名，封堵 CRLF/控制符/分隔符/NFKC 全角 SNI 线级绕过（`4,703 passed`）。
- `a973052` **`PR-55B`**：`_validate_uds`（`str` 且无 `"\x00"`）与 `_normalize_socket_options`（校验可迭代与 3/4 元组并固化生成器为可复用 `tuple`）；`_AsyncIOStream.start_tls` 统一走 `_normalize_timeout` 修复超大超时 `OverflowError`；`MockTransport.__init__` 前置校验 `callable(handler)`（`4,706 passed`）。
- `c76d363` **`PR-55C`**：`create_ssl_context(cert=...)` 改为 `cert is not None` 封堵假值绕过（`0`/`False`/`""`/`()`/`[]`/`{}`）；`Proxy.__init__` 跨 4 种代理协议前置校验 `auth` UTF-8 可编码性（**`4,708 passed`**）；3 轮 `bench_e2e_loopback.py` 实测零退化。
- **新增 3 个本地 `upstream/*` 独立 PR 分支（基于 `e347fb5`，全过 `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` 首轮 `APPROVE`，总数 `43 → 46`，切回后确认 `benchmarks/lab/patches/*.patch` 0 CRLF）**：
  - `#44` `upstream/fix-transport-socket-options-timeout-and-mock` (`61f02d2`, `100 passed`)
  - `#45` `upstream/fix-bounded-redirect-drain-and-303` (`1fb9b51`, `121 passed, 1 skipped`)
  - `#46` `upstream/fix-bounded-streaming-decompression` (`6e90066`, `168 passed`, `httpx/_decoders.py` 100%)

## 2. Wave 29 全部完成（`PR-54A..PR-54C` + 4 个新本地 `upstream/*` PR 分支 `#40..#43`，7/7 首轮 `APPROVE`）
- `6ae057f` **`PR-54A`**：`_to_credential_bytes` 封堵 `BasicAuth(memoryview(b"a:b"), ...)` RFC 7617 `:` 绕过并统一校验 `BasicAuth`/`NetRCAuth`/`DigestAuth` 凭据类型为 `(str, bytes)`，`FunctionAuth.__init__` 前置校验 `callable(func)`（`4,692 passed`）。
- `edee117` **`PR-54B`**：`Request.__init__` 与 `BaseClient._merge_cookies` 拒绝假值非法 `cookies` 容器；`Client.send()` / `AsyncClient.send()` 前置 `isinstance(request, Request)` 防清理二次 `AttributeError`（`4,696 passed`）。
- `5050cd1` **`PR-54C`**：校验 `Request`/`Response` 与 `BaseClient` 的 `extensions`、`history`、`method`、`status_code`（拒 `bool` 保留 `codes`/`HTTPStatus`）、`default_encoding` 与 `Response.encoding.setter`（**`4,699 passed`**）。
- **新增 4 个本地 `upstream/*` 独立 PR 分支（基于 `e347fb5`，全过 `mypy httpx tests` 60 文件 + 100% 变更分支覆盖 + `7a97d618` 首轮 `APPROVE`，总数 `39 → 43`）**：
  - `#40` `upstream/fix-basic-auth-memoryview-bypass-and-auth-validation` (`c5486b5`)
  - `#41` `upstream/fix-lone-surrogates-and-queryparams-validation` (`6a83ae4`)
  - `#42` `upstream/fix-spooled-rollover-and-peek-filelike-length` (`f737326`)
  - `#43` `upstream/fix-request-response-constructor-validation` (`94e22fa`)

## 2. Wave 28 全部完成（`PR-53A..PR-53D` + `.gitattributes`，6 项审计实测问题全清）
- `49cdf41` **`PR-53A`**：`Headers` 校验与 `MutableMapping[str, str]` 契约加固（含 `Headers.__init__`/`update` 拒绝假值非可迭代容器 `0`/`False`/`0.0`，`7a97d618` v2 `APPROVE`，`4,682 passed`）。
- `f2f0e2a` **`PR-53B`**：`httpx/_types.py` `CookieTypes` 放宽为 `Mapping[str, str]`；`Cookies` 校验列表项形状及 `domain`/`path` 类型（`7a97d618` 首轮 `APPROVE`，`4,685 passed`）。
- `16288a5` **`.gitattributes`**：强制 `benchmarks/lab/patches/*.patch text eol=lf`，根治 Windows `core.autocrlf=true` 切分支时给 patch 文件写入 CRLF 的问题。
- `6b67a0e` **`PR-53C`**：`QueryParams` 形状/容器校验（同步封堵 `URL.__init__`/`copy_with` 与 `BaseClient._merge_queryparams` 假值容器绕过），并将 `PERCENT()` / `_quote_query_plus()` 孤立 UTF-16 代理统一转为 `InvalidURL`（`7a97d618` v2 `APPROVE`，`4,687 passed`）。
- `ea53af3` **`PR-53D`**：`_is_seekable_filelike` 早期拒绝已关闭流、安全解包 `SpooledTemporaryFile`（含 `GzipFile(fileobj=spooled)` 零 rollover 及 `Mock`/`MagicMock(spec=SpooledTemporaryFile)` 零崩溃）；`peek_filelike_length` 用 `try/finally` 还原游标并捕获 `(AttributeError, OSError, TypeError, ValueError)`；`Timeout.__init__` 四参数全给时仍校验位置默认 `timeout`（`7a97d618` v2 `APPROVE`，**`4,690 passed`**）。

## 2. Wave 27 全部完成（`PR-52A` + 6 个新本地 `upstream/*` PR 分支 `#34..#39`）
- `bf721a5` **`PR-52A`**：基于 `cProfile` 剖析落地 4 处 `httpx` 自有热路径优化——`_normalize_timeout_extension` `dict[str, float]` 快路径（`-76.1% / 4.17×`）、`Cookies.extract_cookies` 仅解 `Set-Cookie`/`Set-Cookie2`（`-30.7% / 1.44×`）、`BaseClient.build_request` 单次合并 `base_url` + `/path` + `params`（`-19.3% / 1.24×`）、`Request._prepare` 免集合分配 + `ParseResult.netloc` 免列表拼接（`7a97d618` 首轮 `APPROVE`，**`4,678 passed`**，3 轮环回实测无退化）。
- **新增 6 个本地 `upstream/*` 独立 PR 分支（均基于 `e347fb5`，零实验文档，全过 `7a97d618` `VERDICT: APPROVE`，总数 `33 → 39`）**：
  - `#34` `upstream/fix-cli-json-import-and-download-name` (`9562cd7`)
  - `#35` `upstream/fix-auth-fail-closed-mode-mismatch` (`48124e2`)
  - `#36` `upstream/fix-event-hooks-validation` (`cee1ed4`)
  - `#37` `upstream/fix-manual-redirect-auth-isolation` (`1b6fb2f`)
  - `#38` `upstream/fix-cookies-type-and-presend-stream-cleanup` (`993c729`，顺带修复上游 `httpx/_types.py` `CookieTypes` 为 `Mapping[str, str]`，`mypy httpx tests` 60 文件全绿)
  - `#39` `upstream/fix-proxy-auth-and-sni-isolation` (`617487b`)

## 2. Wave 26 全部完成（`PR-51A..PR-51D`，4 项本地提交，9 项实锤外层边界缺陷全清）
- `db9235f` **`PR-51A`**：ASGI 响应消息/头容器与逐项类型校验（拒绝 `str`/`bytes`/`bytearray`/`memoryview`/`Mapping`）+ RFC 9110 头名与 `\r`/`\n`/`\x00` 原子拒收；WSGI 头键值 `str` 校验与 RFC 9110 头名校验（`4,634 passed`）。
- `513d239` **`PR-51B`**：`Cookies.__init__` / `_scope_cookies_for_url` 支持任意 `Mapping` 并对非法类型抛 `TypeError`；`Client`/`AsyncClient` `request`/`stream`（含 `-W error` 下的 `DeprecationWarning`）及 `_api.py` `request`/`stream` 发送前异常确定性单次关闭 `content` 流（`4,644 passed`）。
- `27e50a8` **`PR-51C`**：`FileField._rewind_for_read` 在 `seek(0)` 失败且 `tell() != 0` 时重抛防静默截断；`_iter_file_items` 校验 `files` 容器与非 `Mapping` 元素；`IteratorByteStream`/`AsyncIteratorByteStream` 校验 `.read`/`.aread` 可调用；`encode_text`/`encode_html` 校验 `str`；multipart 参数转义 DEL `0x7F -> %7F`（`4,667 passed`）。
- `b312540` **`PR-51D`**：CLI `print_response`/`validate_json` 捕获 `RecursionError`；`_format_download_name` 安全处理缺失/`None`/`bytes`/`bytearray`/`int` `.name` 并转义 Rich 标记；`main()` 捕获可选依赖 `ImportError` 优雅退出（**`4,671 passed`**）。

## 2. Wave 25 全部完成（`PR-50A..PR-50C`，3 项本地提交 + 实时 H2 压测与环回回归全绿）
- `f6f67bf` **`PR-50A`**：`_read_bounded()`/`_aread_bounded()` 保护已消费/已关闭中间响应防 Hook 触发 `StreamConsumed`/`StreamClosed`；`BaseClient.base_url.setter` 重限定已有无域名 Cookie；相对/无主机 URL 带 Cookie 安全短路；`_send_single_request()` 捕获 `_transport_for_url` 异常关闭 `request.stream`（`4,568 passed`）。
- `fb56f2f` **`PR-50B`**：共享 `_is_async_only_auth`/`_is_sync_only_auth`（含实例级覆盖与 `requires_request_body` 单次关闭）对跨模式 `Auth` fail-closed；`_validate_sync_auth_flow`/`_validate_async_auth_flow` 校验非生成器/关闭未等待协程/安全 `finally` 并将空 flow 统一为 `RuntimeError`（`4,580 passed`）。
- `ff7c412` **`PR-50C`**：`_normalize_event_hooks()` 统一校验 `__init__` 与 setter（支持 `None` 重置、拒未知键及 `str`/`bytes`/`memoryview`/`Mapping`/非可调用），`_invoke_async_event_hook()` 拒绝同步 Hook，派发前快照 `list(...)`；`_asyncio_backend.py` 用 `_normalize_timeout()` 与加固 `sleep()` 拒绝 `bool`/`NaN`/非数字且无 `OverflowError`（**`4,586 passed`**）。
- **Wave 25 压测与基准**：`run_w25_stress.py` `findings: []`、`sockets_delta=0`、`warnings_count=0`、全池 `0/0/0`、`W1..W5` 全 `true`；`bench_e2e_loopback.py --rounds 3`（default & opt-in `asyncio`）确认 Wave 21–24 零退化；确认 `httpcore 1.0.9` Section 6F Issue 3 H2 肥包重定向流控窗口死锁并补充归档。

## 3. Wave 24 全部完成（`PR-49A..PR-49E`，5 项本地提交 + 压测复验全绿）
- `ab11a6e` **`PR-49A`**：`_AsyncIOStream.start_tls()` 拒绝 `check_hostname=True` 下空/`None` `server_hostname`、防 `OverflowError` 泄漏、透传 `ssl_handshake_timeout`；`create_ssl_context(verify="")` 抛 `ValueError`；`SSLKEYLOGFILE` + `trust_env=False` 按 Python `>= 3.13` 保持 `VERIFY_X509_PARTIAL_CHAIN | VERIFY_X509_STRICT`（`4,527 passed`）。
- `0191c1a` **`PR-49B`**：出站传输层在非明文 HTTP 正向代理路径一律剥离 `Proxy-Authorization`；`https://` 代理传输层校验后剥离 `extensions["sni_hostname"]` 防外层 MITM 证书混淆；`NO_PROXY` 大写协议与 `scheme://*` 归一化（`4,532 passed`）。
- `8cf84a8` **`PR-49E`**：重定向与 401/认证中间响应改用 `<= 64 KiB` 有界流式排空（复用 `PR-48A` 防 80 MiB 肥包与 16 MiB gzip 炸弹 OOM）；`max_redirects` 前置拦截（保留 `TooManyRedirects.request = next_request`）；`303 See Other` 对 `GET` 也剥离请求体与相关头（`4,539 passed`）。
- `bf93a22` **`PR-49D`**：`Client(base_url=..., cookies=...)` 初始 Cookie 域限定；`_scope_cookies_for_url`/`_filter_domainless_cookies` 保留 `DefaultCookiePolicy` 配置（含 `blocked_domains`）；跨源及 HTTPS→HTTP 降级重定向粘性过滤无域名 Cookie（`4,543 passed`）。
- `93242b3` **`PR-49C`**：`_build_redirect_request()` 标记 `_is_redirect` 与粘性 `_suppress_client_auth`，隔离手动 `client.send(response.next_request)` 下的 `Client(auth=...)`、`DigestAuth` 跨源 401 及 `Location` userinfo（`4,549 passed`）。
- **Wave 24 扩展安全压测复验（`run_sec_stress_post.py`）**：`findings: []`（2 P1 → 0）、`sockets_delta = 0`、`warnings_count = 0`、所有 `post_close_pool = 0/0/0`、`D3` 20×4 MiB 肥包链 `history_buffered_mib: 80.0 → 0.0`（`traced_peak_delta: 0.35 MiB`, `rss_delta: 0.29 MiB`）、`B2/B3` `true → false`、`B6` MITM 代理 0 凭据泄露、`E1/E2` 全 `false`。

## 4. 历史关键提交摘要（Wave 21–23，基准 `4,523 passed`）
- **Wave 21（URL 冲突校验 & `DigestAuth` 401 多路径 Cookie）**：
  - `af03c3d` `PR-46A`：拒绝 `raw_path` 与 `path`/`query`/`params`、`query` 与 `params`、`netloc` 与 `host`/`port` 等冲突参数。
  - `024c629` `PR-46B`：`DigestAuth` 401 重试通过 `Request._cookie_header_snapshot` 保留同域名其他路径未被撤销的同名 Cookie。
- **Wave 22（100 并发连接池压测与传输层诊断）**：
  - `9d1db9f` `PR-47A`：补全空 `httpcore` 超时异常消息并为 `PoolTimeout` 附加无凭据诊断信息。
  - `887a9bb` `PR-47B`：前置校验 `Limits`、统一 `http2=True` 立即 `import h2`、`AsyncIOStream` 并发 waiter 防重入。
  - `70b4fef` `PR-47C`：`PoolTimeout` / `LocalProtocolError` 明确提示 HTTP/2 并发流饱和；`d28f81b` 归档上游 `httpcore` 4 项 issue 草稿。
- **Wave 23（1 GiB 流式上传下载、有界解压与早拒清理）**：
  - `a2bff4f` `PR-48A`：`gzip`/`deflate`/`br`/`zstd`/`MultiDecoder` 64 KiB 有界增量流式解压（128 MiB gzip 峰值 `207 → 1.4 MiB`，`-99.3%`）。
  - `ec8085a` `PR-48B`：`HTTPTransport`/`AsyncHTTPTransport` 跟踪上传迭代器，早拒 `413`/取消/异常确定性关闭。
  - `8cd2870`：记录 Wave 23 及 1 GiB 实测（RSS 全程平直 `45–58 MiB`，`sockets_delta=0`）。

## 5. 踩过的坑（务必避雷）
- **PowerShell 5.1**：不支持 `&&` / `||`，命令串联必须用 `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`；多行内联 Python 用 `@' ... '@ | .\venv\Scripts\python.exe -`。
- **根目录残留文件**：跑 `tests/test_config.py::test_load_ssl_with_keylog` 会在根目录生成空文件 `test`，跑覆盖率会生成 `.coverage`；每次提交前务必删除。
- **覆盖率 `--source` 语法**：必须传**点分模块名**（如 `httpx._config,httpx._transports._asyncio_backend`），传斜杠路径会报 `module-not-imported` 导致无数据。
- **只读子代理与 pytest 约束**：禁止在只读 `research` 子代理里跑 `tests/test_config.py` 或 `tests/client/test_proxies.py`；全量 `pytest` 必须单进程跑，勿开并发 worker。
- **契约与不变量**：`httpx/_models.py` 与 `httpx/_auth.py` 禁裸 `assert`（`test_pr36g` 强检）；`test_pr1`/`test_pr12`/`test_pr32d` 在 `MockTransport` 上断言同源重定向保留 `Proxy-Authorization`（因此 `PR-49B` 在出站传输层而非 `MockTransport` 剥离）；`test_sync_async_parity` 断言 `TooManyRedirects.request` 为 `next_request`（`PR-49E` 先构建并设置超时后再前置校验 `max_redirects`）。
- **压测脚本位置**：Wave 24 扩展后置安全压测位于 `C:\Users\hezha\.gemini\antigravity-cli\brain\99aceff7-d9d9-4f79-9fdd-88915c7c2cdd\scratch\sec_tls_proxy_redirect_w24\run_sec_stress_post.py`。

## 6. 下一步主线（Wave 34 — 全本地提交，严禁 `git push`）
1. **Part A — 剩余 `httpx` 自有热路径剖析与定向优化（唤醒 `30e37cb1` 基于 `ebe8aa5` 剖析）**：
   - 评估 `URL.__init__` / `Response.__init__` / `MultipartStream` / `HTTPTransport` 响应构造等剩余热点，只做前后空闲 CPU 实测收益明确（`>= 15%`）且零回归的守卫快路径。
2. **Part B — 下一批独立本地 `upstream/*` PR 分支（`#60..#64`，基于 `origin/master@e347fb5`，严禁 push）**：
   - `#60` `PR-53A` `Headers` 校验与 `MutableMapping` 加固
   - `#61` `PR-51C` + `PR-57C` multipart `FileField` rewind 截断与已关闭 `BytesIO`
   - `#62` `PR-58X1..X4` 审计流清理与负超时同步/异步一致
   - `#63` `PR-44G` WSGI 下划线头伪造与 PEP 3333 加固
   - `#64` `PR-37A` + `PR-42B` 运行时 `Timeout(inf/-1/0/NaN)` 一致性

## 7. 常用测试与基准命令
```powershell
# 1) 静态检查（格式 + lint + strict 类型检查）
.\venv\Scripts\ruff.exe format --check httpx tests/lab/test_pr49a_tls_verification_hardening.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .\venv\Scripts\ruff.exe check httpx tests/lab/test_pr49a_tls_verification_hardening.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .\venv\Scripts\mypy.exe --strict httpx

# 2) PR-49A 定向测试 + 分支覆盖率（点分模块名！）
.\venv\Scripts\coverage.exe run --branch --source=httpx._transports._asyncio_backend,httpx._config,tests.lab.test_pr49a_tls_verification_hardening -m pytest tests/lab/test_pr49a_tls_verification_hardening.py tests/test_config.py tests/lab/test_pr23b_tls_and_proxy_config.py tests/lab/test_pr10b_asyncio_backend_parity.py tests/lab/test_pr16a_asyncio_backend_p1.py tests/lab/test_pr24b_asyncio_backend_parity.py -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .\venv\Scripts\coverage.exe report --show-missing; Remove-Item -Force -ErrorAction SilentlyContinue test, .coverage

# 3) 全量离线单进程回归（每次提交前必跑）
.\venv\Scripts\pytest.exe -m "not network" -k "not test_download and not (test_timeouts and test_write_timeout)" -q; Remove-Item -Force -ErrorAction SilentlyContinue test, .coverage

# 4) 基准与 Wave 24 安全压测
.\venv\Scripts\python.exe benchmarks/lab/bench_e2e_loopback.py --rounds 3
.\venv\Scripts\python.exe benchmarks/lab/bench_h2_tls_loopback.py --rounds 3
.\venv\Scripts\python.exe C:\Users\hezha\.gemini\antigravity-cli\brain\b49efedc-9fc6-4493-991b-722e904626f1\scratch\sec_tls_proxy_redirect_w24\run_sec_stress.py
```

---

# HTTPX Hardening Lab — Persistent Agent Memory & State

- **Workspace**: `D:\oss-labs\httpx`
- **Branch**: `ai-lab/httpx-hardening` (Base: `e347fb5`, HTTPX `0.29.0`)
- **Python Toolchain**: `venv\Scripts\python.exe` (CPython 3.12.14), `venv\Scripts\pytest.exe`, `venv\Scripts\mypy.exe`, `venv\Scripts\ruff.exe`, `venv\Scripts\coverage.exe`
- **Heartbeat Task**: `b49efedc-9fc6-4493-991b-722e904626f1/task-4593` (`*/15 * * * *`, `IsDaemon: true`; silent when idle — zero tool calls and no chat recap; update `HOURLY_BRIEF.md` only on commits, milestones, or new decisions)

## Subagent Lifecycle & Small-Batch Commit Policy (Effective 2026-11-29 01:23 +08:00)
- **Persistent Role-Pinned Subagents (User Directive 01:23, Mandatory)**:
  - Keep **one persistent conversation per role** running continuously via `send_message` — do **NOT** rotate/kill/respawn subagents per task or per milestone.
  - Replace a role's subagent **ONLY** when one of 3 conditions occurs: (1) context pressure (`上下文吃紧`), (2) two consecutive zero-output rounds (`连续两轮零产出`), or (3) the role completely switches track (`角色彻底换赛道`).
  - **Before replacing** any subagent, ALWAYS write a handover entry into `MEMORY.md`.
- **Small-Batch Commit Rule (User Directive 22:55, Mandatory)**: Commit EVERY self-contained small slice (1–4 files) immediately once it passes static/test/coverage/review gates — commit frequency MUST stay ahead of change accumulation; NEVER pile up 10+ uncommitted files across a whole round.

## Active Persistent Subagent Roster
| Role | Type | `conversationId` | Ownership / Scope | Status |
|---|---|---|---|---|
| **Read-Only Reviewer & Protocol Auditor** | `research` | `1ea899e7-aa96-4830-96e7-c63d2ddaef81` | Read-only pre-commit diff review (`VERDICT: APPROVE` / `REQUEST_CHANGES`) & targeted protocol/decoder audits (ZERO writes) | Active (idle — approved PR-20A v2) |
| **Red-Team Quality Spot-Check Auditor** | `research` | `0a39d47e-d1c9-4bb1-a29e-ff77cad7f4ea` | Independent read-only red-team audit of recent commits & PR-21A/B/C remediation verification (ZERO writes) | Active (idle — final `APPROVE` on PR-21C/A/B, all 9 findings closed) |
| **Deep 4-Category Read-Only Auditor** | `research` | `bb29579c-2220-4a6e-b49d-cab1daf13ded` | Full-codebase deep audit across cross-origin auth leaks, unclosed exception streams, sync/async parity, URL parsing (ZERO writes) | Active (idle — approved PR-22A1, PR-22B, PR-22C; all 11 findings closed) |
| **Security & Redirects Implementer** | `self` (`share`) | `5fbd87ae-4ecf-4f06-8032-d5cdf3b98f52` | Isolated worktree implementer for cookies, redirects, `NO_PROXY`, security fixes | Active (idle — PR-22A1 landed) |
| **Stream & Sync/Async Parity Implementer** | `self` (`share`) | `ef0ba5fc-0bf0-4404-8d36-54b33b2a1bd1` | Isolated worktree implementer for stream cleanup, sync/async parity, ASGI/WSGI lifecycle | Active (idle — PR-22B landed) |
| **URL, Parsing & Codec Implementer** | `self` (`share`) | `4d4780b8-82cd-49e7-a2ff-d3f2faf39b9c` | Isolated worktree implementer for URLs, QueryParams, Headers, Multipart, codecs | Active (idle — PR-22C landed) |

## Retired Persistent Subagents — Final Handover Log (DO NOT revive/dispatch)

| Slot | Type | Role | `conversationId` | Ownership | Final Completed Handover (Through Commit #29 `35e6d63`) |
|---|---|---|---|---|---|
| **Slot 1** | `httpx-core-agent` | Core Security & URL Engineer | `1c5d10f0-c863-42ec-94dc-570392384e5d` | `httpx/` ONLY | Completed PR-1..PR-12 (`fe9b10e`..`d5ba8cd`), including PR-10B opt-in native `asyncio` backend (`337/337 = 100%`), PR-11 typing/complexity cleanup (0 bare `# type: ignore`, `urlparse` cc 50→16), and PR-12 5-P1 red-team fixes. Zero uncommitted work left. Retired cleanly. |
| **Slot 2** | `httpx-fuzz-bench-agent` | Parity, Fuzz & Bench Engineer | `223f71bb-d4d8-423a-b211-46b5ea1388b2` | `tests/lab/`, `benchmarks/lab/` ONLY | Completed all lab parity/fuzz/soak/TLS/H2/proxy/PR-10B (`519/519`)/PR-11/PR-12 (`434/434`) suites, `proto_httpcore_pool.py`, `test_proto_httpcore_pool_correctness.py` (`602/602`, all 6 scenarios), `bench_h2_tls_loopback.py`, `test_pr12_h2_resilience_and_edges.py` (`274/274`), and `httpcore_o1_connection_pool.patch` v2 (`35e6d63`). Zero uncommitted work left. Retired cleanly. |
| **Slot 3** | `reviewer-agent` | Security & Parity Auditor (Read-Only) | `afa73618-9f58-41e9-9440-67db628c608d` | Read-only (ZERO writes) | Issued strict red-team `VERDICT: APPROVE` across all 29 commits (`fe9b10e`..`35e6d63`), all 3 upstream PR branches (`7d2405a`, `c9a1e27`, `a06eb70`), and `httpcore_o1_connection_pool.patch` v2. Retired cleanly; pre-commit diff reviews now use fresh read-only `DeepInvestigator`. |

## Key Audit Findings Index (From `reviewer-agent` Round 1 Audit)

- **P0-1** `DigestAuth` (`_auth.py:190-328`, `_utils.py:91-92`): Cross-origin challenge reuse, cross-origin 401 hijack, quoted-string/CRLF injection, uncaught `ValueError`/`IndexError`/`KeyError`, permanent `_last_challenge` state poisoning, case-sensitive auth-params, `Cookie` header overwrite.
- **P0-2** Redirect `Proxy-Authorization` (`_client.py:552-560`): Not stripped on cross-origin OR HTTP->HTTPS upgrade (leaks into CONNECT tunnel to origin).
- **P0-3** `MultipartStream`/`FileField` (`_multipart.py:56-67, 134-201, 235-241`): Body-level MIME header CRLF injection / boundary smuggling (bypasses `h11`), in-place mutation of caller `headers` dict, `"content-type" in key.lower()` substring bug, boundary CRLF/case bug + Windows `_TemporaryFileWrapper` text-mode bypass (`_multipart.py:162`).
- **P0-4** `_send_single_request` (`_client.py:1013-1034, 1729-1749`): Response/connection leak if `extract_cookies` or `logger.info` raises.
- **P0-5** `Client`/`AsyncClient` lifecycle (`_client.py:1263-1305, 1978-2019`): Partial mount failure leak in `__enter__`/`__aenter__`, first-exception skips remaining mounts in `close`/`aclose`/`__exit__`/`__aexit__`.
- **P1-1** URL & Redirect Parsing (`_urlparse.py`, `_urls.py`, `_client.py:521-544`): Uppercase scheme skips default port normalization, `AUTHORITY_REGEX` `:?(?P<port>...)` accepts `[::1]8080`, `normalize_port` accepts `-80`/`99999`/`8_0`/`+80`, IPv6 `netloc` `copy_with` crash, IPv6 case normalization, multi-label IDNA decode + invalid punycode `IDNAError` crash, `_redirect_url` leaks `InvalidURL` from `copy_with`/`join`.
- **P1-2** `URLPattern`/`NO_PROXY` (`_utils.py:63-76, 172-224`): Wildcard priority inversion, IPv4 CIDR dropped as URL path, IPv6 CIDR/`[::1]` crash, `all://host:80` port mismatch.
- **P1-3** Credential log leakage (`_client.py:1025, 1740`, `_models.py:496, 808`): URL password printed plaintext in INFO logs, `Request.__repr__`, and `raise_for_status`.
- **P1-4/5/6/7/8** Dual-Stack Lifecycle & Streaming: `_send_handling_auth` return-window leak, `Auth` inner generator unclosed, `max_redirects=0` breaks `DigestAuth` & `302->401` loses redirect history, `HTTPTransport.close()`/`ResponseStream.close()` missing `map_httpcore_exceptions()`, `chunk_size <= 0` data corruption, `IteratorByteStream` silent empty body on redirect, `stream()` missing `cookies` deprecation warning.
- **Perf Hotspots**: `Headers.update` O(N*M) + encoding bug, `Headers.__contains__` list alloc & redundant `.lower()`, `Cookies.extract_cookies` unconditional `email.message.Message` allocation when no `Set-Cookie`, `urlparse` char loop & `quote()` regex on non-`%` strings, `ByteChunker`/`TextChunker`/`LineDecoder` buffer copies.

## Commits Landed on `ai-lab/httpx-hardening`
1. `fe9b10e` `chore(lab): initialize baseline, roadmap, decisions, and agent registry`
2. `17ee981` `fix(security): harden cross-origin Proxy-Authorization, URL/IPv6/IDNA parsing, and Windows multipart validation` (PR-1 v3 + RISK-1; `VERDICT: APPROVE`; 100% cov)
3. `fff7cd5` `test(lab): add deterministic Sync/Async parity harness, security fuzzer, and core micro-benchmarks` (251 lab tests, 28 benchmarks; `VERDICT: APPROVE`; 100% cov)
4. `7a59b80` `test(env): isolate OS registry system proxies in clean_environ fixture` (`VERDICT: APPROVE`; 147 proxy/client/utils/exceptions tests green)
5. `fc97ce2` `fix(security): harden DigestAuth origin isolation, RFC 9110 parsing, and anti-poisoning` (PR-2 v2 / RISK-2; `VERDICT: APPROVE`; 100% cov: `_auth.py` 310/310, `test_pr2_digest_auth.py` 421/421)
6. `2edee08` `fix(security): harden multipart MIME headers and boundary validation` (PR-3 v2 / RISK-4; `VERDICT: APPROVE`; 100% cov: `_multipart.py` 178/178, `test_pr3_multipart_crlf.py` 106/106; eliminated `# type: ignore`)
7. `4e506ad` `fix(reliability): eliminate sync/async stream and mount leaks with bounded cancellation shielding` (PR-7 v2 / RISK-3 & RISK-5; `VERDICT: APPROVE`; 100% cov: `test_pr7_leaks_and_parity.py` 663/663, `test_pr7_cancel_and_pool_soak.py` 393/393 — 6,000-req real loopback `h11` soak + stuck-server cancel discard + bounded shield; pushed to `github/ai-lab/httpx-hardening`)
8. `76da83c` `fix(security): harden URLPattern priority, CIDR/IPv6 matching, and NO_PROXY parsing` (PR-4 v2; `VERDICT: APPROVE`; 100% cov on modified lines; pushed)
9. `e88a2ab` `bench(lab): add real-socket h11 loopback E2E benchmark, profiler, and severity-sorted upstream candidates` (`bench_e2e_loopback.py` v1, severity-sorted `UPSTREAM_CANDIDATES.md`, `DECISIONS.md`; `VERDICT: APPROVE`; pushed)
10. `d26c969` `fix(security,reliability): scrub URL passwords, harden ASGI cleanup, align Headers/streaming parity, and add lifecycle profiler` (PR-5 + PR-8 + ASGI v2; pushed)
11. `1f7b662` / `f4f206b` / `c6d0879` / `fb191cf` / `e23187a` / `0cf957b` / `0448b1a`: Phase 3 real-socket E2E/subclass/multipart/transport/TLS suites + `bench_vs_competitors.py` + `--full-stack` profiler (all 100% cov, pushed)
18. `5341e32` `perf(core): accelerate Cookies, Headers, Request, Response.read/aread, and URL.__eq__ hot paths` (PR-9 v3; `VERDICT: APPROVE`; 100% cov; pushed)
19. `997cf08` / `102f143` / `481d6f5` / `b7d9aba` / `82b156b`: 6-layer async diagnosis + downstream proposals + **PR-10A** (`481d6f5`, 8 core modules, 1st-try `APPROVE`, 100% cov) + Phase 4 & H2/CONNECT tests (pushed)
24. `94e8873` `perf(transport): add explicit opt-in native asyncio AsyncNetworkBackend with full TLS/H2/proxy parity` (PR-10B v2; `VERDICT: APPROVE`; `337/337 = 100%` cov; 1,979 full-suite tests 0 backend failures; pushed)
25. `f86ff88` `bench(lab): add opt-in --backend {default,asyncio} CLI option across loopback, competitor, and layer benchmarks` (pushed)
26. `3f84d72` `test(lab): add 100%-coverage native asyncio backend edge and parity test suite` (`519/519 = 100%` cov; `VERDICT: APPROVE`; pushed)
27. `bd96f30` `refactor(typing,urlparse): eliminate bare type-ignores, fix CLI cookies deprecation, and reduce urlparse complexity` (PR-11; `VERDICT: APPROVE`; 0 bare `# type: ignore`; 100% cov; pushed)
28. `d5ba8cd` `fix(security,parity): strip redirect metadata, canonicalize IPv6 origins, close WSGI/upload streams, align backend errors, and harden decoders` (PR-12; `VERDICT: APPROVE`; `434/434 = 100%` cov; 2,056 passed; pushed)
29. `35e6d63` `perf(lab): add verified httpcore O(1) pool patch, 6-scenario correctness suite, TLS 1.3 HTTP/2 benchmark, and D3 upstream proposal` (Phase 5; `VERDICT: APPROVE`; `602/602` + `274/274 = 100%`; `2,056 passed, 0 failed` on isolated patched `httpcore` copy; pushed)
30. `7594b80` `fix(models,decoders): harden RFC 8288 Link parser, gzip/deflate EOF integrity, and x-gzip/unsupported Content-Encoding` (PR-13; `VERDICT: APPROVE`; `190 failed -> 322 passed`, `680/680` + `46/46 = 100%` stmt+branch cov; `2,378 passed, 0 failed`; pushed)
31. `7755924` `perf(lab): add verified h2/hyperframe lazy-trace & O(1) repr patches and D4/D5 upstream proposals` (`VERDICT: APPROVE`; `3/3`, `216/216` + `8/8 = 100%` cov; pending `github` GCM re-auth push)
32. `15bb8d4` `fix(security,parity,perf): harden cookie/port/NO_PROXY isolation, stream/ASGI/WSGI lifecycle, and asyncio H2 read watermarks` (PR-14; `VERDICT: APPROVE`; `280/280` modified lines + `1,189/1,189` test stmts = 100%; `2,425 passed, 0 failed, 1 skipped`)
33. `86bba3a` `fix(decoders): reject deflate trailing data/Adler-32 bypass, fix zstd multi-frame reset and BOM-less UTF-16/32` (PR-15A; `VERDICT: APPROVE`; `9 failed -> 411 passed`, `42/42` modified lines + `140/140` & `14/14` branches = 100%; `2,434 passed, 0 failed`)
34. `131339b` `fix(models): reject RFC 2231 NUL/non-text charsets and validate callable default_encoding` (PR-15B; `VERDICT: APPROVE`; `4 failed -> 110 passed`, `14/14` modified lines + `70/70` & `8/8` branches = 100%; `2,438 passed, 0 failed`)
35. `7b46883` `fix(transport): abort asyncio transport on pending-write close, reject NaN timeouts, and align start_tls/write errors` (PR-16A; `VERDICT: APPROVE`; `4 failed -> 58 passed`, `31/31` modified lines + `183/183` test stmts = 100%; `2,442 passed, 0 failed`)
36. `b3f1948` `fix(transport): preserve replayable ASGI streams across redirects and close inner WSGI generators` (PR-16B; `VERDICT: APPROVE`; `3 failed -> 132 passed`, `wsgi.py` 100% + `asgi.py` modified 100% + `120/120` & `14/14` branches = 100%; `2,445 passed, 0 failed`)
37. `e85f8eb` `fix(models): enforce RFC 8288 link rules, immutable bytes fast paths, subclass guards, and atomic cross-encoding Headers.update` (PR-17A; `VERDICT: APPROVE`; `5 failed -> 467 passed`, `42/42` modified lines + `113/113` & `4/4` branches = 100%; `2,450 passed, 0 failed`)
38. `5e39b75` `fix(decoders,models): coerce ByteChunker bytes, enforce RFC 9110 Content-Encoding OWS, and harden Brotli/Zstd/TextDecoder edges` (PR-17B; `VERDICT: APPROVE`; `6 failed -> 487 passed`, `35/35` modified lines + `120/120` & `8/8` branches = 100%; `2,456 passed, 0 failed`)
39. `c0a42e6` `fix(client,urls): update IPv6 canonical redirect Host, harden default-auth/max_redirects, and fix URL.__eq__ transitivity` (PR-18A; `VERDICT: APPROVE`; `10 failed -> 210 passed`, `12/12` modified lines + `136/136` & `4/4` branches = 100%; `2,466 passed, 0 failed`)
40. `1be167b` `fix(config,auth,multipart): redact Proxy.__repr__ headers, handle case-insensitive Digest qop, and quote-aware boundary parsing` (PR-18B; `VERDICT: APPROVE`; `5 failed -> 282 passed`, `44/44` modified lines + `43/43` & `6/6` branches = 100%; `2,471 passed, 0 failed`)
41. `bb62da4` `fix(client,transport): preserve base_url query/fragments, harden redirect Location/port, and forward proxy pool options` (PR-19A; `VERDICT: APPROVE`; `5 failed -> 177 passed`, `24/24` modified lines + `76/76` & `10/10` branches = 100%; `2,476 passed, 0 failed`)
42. `25e002b` `fix(multipart): reject quoted boundary trailing junk and conflicting duplicate boundaries` (PR-19B; `VERDICT: APPROVE`; `26 failed -> 187 passed`, 100% stmt+branch on modified `_multipart.py` lines & `34/34` + `2/2` test lines; `2,513 passed, 0 failed, 1 skipped`)
43. `b1b01d8` `fix(urlparse): preserve sibling credentials in copy_with and enforce LDH labels in punycode fallback` (PR-19C; `VERDICT: APPROVE`; `23 failed -> 882 passed`, 100% stmt+branch on modified `_urlparse.py` lines & `85/85` + `2/2` test lines; `2,548 passed, 0 failed, 1 skipped`)
44. `39048b3` `perf(lab): add verified httpcore D4 HTTP/2 upload, non-HoL reader, and frame-size patch` (`VERDICT: APPROVE`; `8/8` = `711/711` stmts + `98/98` branches = 100%; stock `2,556 passed`, isolated D4-patched `2,548 passed`, zero `venv/` edits)
45. `9cec6c2` / `03efa61` `docs(lab): record final closed conclusion of decoder exception-swallowing audit in HOURLY_BRIEF` (0 remaining decoder swallowing paths)
46. `c8f0d7e` / `1841c34`: PR-20A (`QueryParams.__hash__`, `URL.join()` hijacks, `Timeout`/`Limits` validation; `2,577 passed`) + verified inline minimal reproducer for decoder audit in `HOURLY_BRIEF.md`
47. `21456b5`: PR-21C — RFC 3986 `URL.join()` + `MAX_URL_LENGTH`, `QueryParams` empty-list & trailing `?`, explicit empty multipart `boundary=""`, `Headers.__init__`/`__setitem__` Unicode/ISO-8859-1 parity (`0a39d47e` `VERDICT: APPROVE`; `270/270` + `6/6` = 100%; `2,600 passed, 0 failed, 1 skipped`)
48. `7be62fd`: PR-21A — single-label vs `.local` cookie/clobbering/expiration isolation (`_StrictCookiePolicy` + `_StrictCookieJar`), redirect `_has_explicit_port` + raw fragment preservation, and `NO_PROXY` trailing `.`/empty `:` guards (`0a39d47e` `VERDICT: APPROVE`; `265/265` + `54/54` = 100%; `2,607 passed, 0 failed, 1 skipped`)
49. `bfe5a15`: PR-21B — deterministic async generator & stream iterator cleanup with `ag_running`/`gi_running` concurrent/re-entrant guards and pre-send `TooManyRedirects`/`request`-hook `request.stream` cleanup (`0a39d47e` final `VERDICT: APPROVE` closing all 9 findings; `946/946` + `100/100` = 100%; `2,623 passed, 0 failed, 1 skipped`)
50. `2e5eda5`: PR-22A1 — IPv4-mapped IPv6 cookie scoping, IPv6 `Domain=[...]` `Max-Age=0` expiration, case-insensitive IDNA/IPv6/`localhost` cookie domain normalization & dot-only `"."` guard, and trailing-dot IPv4 `NO_PROXY`/`URLPattern.matches` (`bb29579c` `VERDICT: APPROVE`; `234/234` + `30/30` = 100%; `2,631 passed, 0 failed, 1 skipped`)
51. `14f97e8`: PR-22B — `ASGITransport` `__aiter__` error leak & unconsumed `307`/`308`/`401`/`407` upload preservation, `WSGITransport(raise_app_exceptions=False)` mid-stream parity, sync `Response._active_stream_iter` + `gi_running` parity, primed `GEN_SUSPENDED`/`AGEN_SUSPENDED` generator cleanup, and `MockTransport` coroutine close (`bb29579c` 1st-try `VERDICT: APPROVE`; `521/521` + `42/42` = 100%; `2,641 passed, 0 failed, 1 skipped`)
52. `ae1123e`: PR-22C — `Response.raise_for_status` multi-`Location` password masking, `DigestAuth` same-URL redirect + wire-ordered `401` cookie revocation (`__Secure-`/`__Host-` & non-ASCII raw headers), `urlparse`/`copy_with` `MAX_URL_LENGTH`, `_merge_url` hostless scheme guard, and transport empty-host `LocalProtocolError` (`bb29579c` final `VERDICT: APPROVE` closing all 11 deep-audit findings; `246/246` + `44/44` = 100%; `2,684 passed, 0 failed, 1 skipped`)
53. `fade877`: PR-23A — single-topic RFC 9112 §6.3 `Transfer-Encoding` + `Content-Length` mutual exclusion in `Request._prepare` & `Response._prepare` (`1ea899e7` 1st-try `VERDICT: APPROVE`; `129/129` + `4/4` = 100%; `2,693 passed, 0 failed, 1 skipped`)
54. `ddb14c7`: PR-23B — single-topic `create_ssl_context(verify=<str>, cert=...)` mTLS client cert loading, simultaneous `SSL_CERT_FILE`+`SSL_CERT_DIR`, and `Proxy` `auth=` precedence / empty `:@` stripping / 2-tuple validation (`1ea899e7` 1st-try `VERDICT: APPROVE`; `httpx/_config.py` `124/124` + `46/46` = 100%; `2,697 passed, 0 failed, 1 skipped`)
55. `80f54a0`: PR-23E — single-topic `Response.charset_encoding` duplicate `Content-Type` iteration & single-quoted/unmatched-quote/control-char charset hardening (`1ea899e7` 1st-try `VERDICT: APPROVE`; `72/72` + `2/2` = 100%; `2,750 passed, 0 failed, 1 skipped`)
56. `d8be23a`: PR-23C — single-topic `NetRCAuth` host normalization (no `default` leak), `BasicAuth`/`NetRCAuth` RFC 7617 `:` username rejection, `_build_auth` 2-tuple check, and pre-yield auth `request.stream` cleanup (`1ea899e7` 1st-try `VERDICT: APPROVE`; `240/240` + `18/18` = 100%; `2,758 passed, 0 failed, 1 skipped`)
57. `84352f9`: PR-23D — single-topic seekable file-like replay + non-seekable/`aread()` `StreamConsumed`, `bytearray`/`memoryview`/`TextIOBase`/dual sync+async streams, and `FileField` part-header dedup & `Content-Disposition` guard (`1ea899e7` 1st-try `VERDICT: APPROVE`; `_content.py` `229/229` + `94/94` = 100% & `286/286` + `16/16` = 100%; `2,765 passed, 0 failed, 1 skipped`)
58. `5bf4bcd`: PR-24A — single-topic `httpx/_main.py` CLI hardening — non-ASCII header/reason decode, Rich markup escaping in `trace()`/`RequestError`, safe `_parse_content_length` (`i64` cap & `>4300`-digit guard), repeated `-d` form grouping, and `_UNSET` falsy `--json` (`0`/`false`/`""`/`[]`/`{}`/`null`) + `-c ""` precedence (`bb29579c` `VERDICT: APPROVE`; `_main.py` `222/222` + `48/48` = 100% & `169/169` + `8/8` = 100%; `2,770 passed, 0 failed, 1 skipped`)
59. `c423cb3`: PR-24B — single-topic `httpx/_transports/_asyncio_backend.py` parity — `read(max_bytes <= 0)` `ValueError`, plain TCP half-close + `proto.is_tls` TLS 1.2 warning fix, IPv6-only bracketed `local_address` stripping (incl. scoped IPv6; rejects `[127.0.0.1]`/`[localhost]`/`[]`), and `start_tls()` cancel `_abort_transport` (`1ea899e7` `VERDICT: APPROVE`; modified lines 100% & `291/291` + `26/26` = 100%; `2,775 passed, 0 failed, 1 skipped`)
60. `ff8ef1f`: PR-24C — single-topic `PERF-1` `httpx/_models.py` `Cookies` hot path — `_parse_cookie_ip` pre-filter, O(1) `_cookie_jar_is_empty` (`jar.__dict__["_cookies"]`, 0 added `# type: ignore`), lazy `_CookieCompatRequest` header delegation + cached `_httpx_raw_host`/`origin_req_host`; verified paired BEFORE/AFTER: `set_cookie_header(3ck)` `-52.9% (2.12x)`, `Client.get(10ck)` `-60.8% (2.55x)`, `AsyncClient.get(10ck)` `-56.1% (2.28x)`, `bool(Cookies)` `2.10x–8.72x` (`bb29579c` `VERDICT: APPROVE`; modified lines 100% & `163/163` + `6/6` = 100%; `2,809 passed, 0 failed, 1 skipped`)
61. `4fa28dd`: PR-25C — single-topic `httpx/_client.py` lifecycle hardening — `_unique_transports()` identity dedup across all 6 `Client`/`AsyncClient` enter/exit/close methods + `_shield_cancellation()` across all 6 `AsyncClient` `await response.aclose()` error/finally paths (`1ea899e7` 1st-try `VERDICT: APPROVE`; modified lines 100% & `359/359` + `26/26` = 100%; `2,818 passed, 0 failed, 1 skipped`)
62. `b3fd820`: PR-25B — single-topic `PERF-3` `httpx/_urlparse.py` & `httpx/_urls.py` hot paths — `_parse_url_parts`/`_parse_authority` fast paths, indexed regex groups, `_SAFE_CHARS_CACHE`, `_tuple_new(ParseResult)`, `URL.copy_with`/`join` & `QueryParams.__str__` fast paths; verified paired BEFORE/AFTER: `urlparse("/v1/users/42")` `-85.3% (6.82x)`, `urlparse(full)` `-57.1% (2.33x)`, `URL(full)` `-59.0% (2.44x)`, `copy_with(raw_path)` `-73.3% (3.74x)`, `copy_with(params)` `-82.7% (5.78x)`, `URL.join` `-59.6% (2.47x)` (`bb29579c` 400-case differential fuzzer 1st-try `VERDICT: APPROVE`; entire `_urlparse.py` `385/385`+`168/168`=100%, entire `_urls.py` `339/339`+`118/118`=100%, `test_pr25b` `177/177`=100%; `2,832 passed, 0 failed, 1 skipped`)
63. `30b6d5f`: PR-26A — single-topic `httpx/_config.py` & `httpx/_utils.py` proxy hardening — reject hostless proxy URLs with redacted error message + trim/skip whitespace-only environment proxy vars (`bb29579c` 1st-try `VERDICT: APPROVE`; modified lines 100% & `129/129` + `6/6` = 100%; `2,840 passed, 0 failed, 1 skipped`)
64. `ffdbfcd`: PR-25A — single-topic `PERF-2` `httpx/_models.py` `Response` hot paths — guarded buffered `ByteStream` `__init__`, ASCII `_prepare`, and buffered `iter_lines`/`aiter_lines` fast paths; verified paired BEFORE/AFTER: `Response(content=)` `-64.7% (2.83x)`, `Response(json=)` `-62.8% (2.69x)`, `Response(text=)` `-74.4% (3.90x)`, `iter_lines(50)` `-54.4% (2.19x)`, `aiter_lines(50)` `-70.3% (3.37x)` (`1ea899e7` 1st-try `VERDICT: APPROVE`; modified lines `90/90`+`62/62`=100% & `350/350`+`4/4`=100%; `2,851 passed, 0 failed, 1 skipped`)
65. `177b291`: PR-26B — single-topic `httpx/_exceptions.py` pickling across all 28 exported exception classes (protocols `0..5`, `copy`/`deepcopy`, `__slots__`, `__getstate__`/`__setstate__`, `__notes__`, type-whitelisted `_reconstruct_exception`) (`bb29579c` `VERDICT: APPROVE`; entire `_exceptions.py` `93/93`+`8/8`=100% & `212/212`+`24/24`=100%; `3,069 passed, 0 failed, 1 skipped`)
66. `3983b93`: PR-26C — single-topic `httpx/_transports/wsgi.py` PEP 3333 `start_response()` `write()` callable support — shared `collections.deque` draining pre/interleaved/trailing writes + `headers_sent` PEP 3333 `exc_info` re-raise (`1ea899e7` `VERDICT: APPROVE`; entire `wsgi.py` `113/113`+`34/34`=100% & `214/214`+`4/4`=100%; `3,075 passed, 0 failed, 1 skipped`)
67. `7b5509e`: PR-26D — single-topic `httpx/_transports/default.py` sync `ResponseStream` parity — tracks `_iter_gen`, closes inner `stream_iter` via `_close_stream_iter`, guards re-entrant `gi_running`, and guarantees `_httpcore_stream.close()` under `_MAP_HTTPCORE_EXCEPTIONS` (`bb29579c` 1st-try `VERDICT: APPROVE`; modified lines 100% & `287/287`+`22/22`=100%; `3,085 passed, 0 failed, 1 skipped`)
68. `3db3353`: PR-26E — single-topic `httpx/_transports/mock.py` return validation & sync/async parity — separates awaitables (closing unawaited/nested coroutines) from non-`Response` returns with unified `TypeError` (`1ea899e7` 1st-try `VERDICT: APPROVE`; entire `mock.py` `33/33`+`14/14`=100% & `163/163`+`8/8`=100%; `3,105 passed, 0 failed, 1 skipped`)
69. `d3f1205`: PR-26F — single-topic `httpx/_transports/asgi.py` protocol hardening & `python -O` safety — replaces all 6 bare `assert`s with explicit `RuntimeError` guards & clean `raise_app_exceptions=False` 500/partial fallback (`bb29579c` 1st-try `VERDICT: APPROVE`; entire `asgi.py` `131/131`+`46/46`=100% & `131/131`+`4/4`=100%; `3,116 passed, 0 failed, 1 skipped`)
70. `f2f8f7e`: PR-27A — single-topic `httpx/_auth.py` RFC 7616 `DigestAuth` compliance — empty `opaque=""`, multi-challenge preference fallback, `-sess` `cnonce-prime` & no-`qop` `cnonce`, `charset=UTF-8` RFC 8187 `username*`, HTAB OWS in `qop` (`1ea899e7` 1st-try red-team `VERDICT: APPROVE`; modified lines 100% & `152/152` branches=100% + `269/269`+`42/42`=100%; `3,126 passed, 0 failed, 1 skipped`)
71. `ee1be8f`: PR-27B — single-topic `PERF-4` `httpx/_client.py` `BaseClient` hot paths — `_merge_queryparams`, `build_request`, `_merge_url`, `_merge_headers`, `_merge_cookies`, `_transport_for_url`/`send`; verified paired BEFORE/AFTER: `_merge_queryparams(QP)` `-74.9% (3.98x)`, `build_request` `-38.4%..-44.5% (1.62x–1.80x)`, `Client/AsyncClient.get` `-15%..-40%` (`bb29579c` 700-case differential fuzzer 1st-try `VERDICT: APPROVE`; modified lines `111/111`+`74/74`=100% & `272/272`=100%; `3,132 passed, 0 failed, 1 skipped`)
72. `cf228db`: PR-27C — single-topic `PERF-5` `httpx/_decoders.py` streaming chunker/decoder hot paths — `ByteChunker`, `TextChunker`, `TextDecoder` C-level UTF-8 fast path (`type(data) is bytes`, 0 diffs across all 118 stdlib codecs), `LineDecoder`, `ZStandardDecoder`; verified paired BEFORE/AFTER: `ByteChunker` `-62.1% (2.64x)`, `TextChunker` `-51.7% (2.07x)`, `TextDecoder` `-57.8% (2.37x)`, `ZStandardDecoder` `-28.0% (1.39x)`, `LineDecoder` `-23.6% (1.31x)` (`1ea899e7` `VERDICT: APPROVE`; entire `_decoders.py` `380/380`+`144/144`=100% & `230/230`+`6/6`=100%; `3,137 passed, 0 failed, 1 skipped`)
73. `86273a8`: PR-28A — single-topic `httpx/_content.py` custom `SyncByteStream`/`AsyncByteStream` pass-through & deterministic cleanup (`bb29579c` 1st-try `VERDICT: APPROVE`; entire `_content.py` `242/242`+`100/100`=100% & `263/263`+`14/14`=100%; `3,145 passed, 0 failed, 1 skipped`)
74. `537f7a9`: PR-28B — single-topic `httpx/_multipart.py` `_infer_filename()` (`bytes`/`PathLike`/`int` fd/surrogate safety + MIME fix) & eager `FileField`/`MultipartStream` validation (`1ea899e7` 1st-try `VERDICT: APPROVE`; entire `_multipart.py` `277/277`+`144/144`=100% & `153/153`+`18/18`=100%; `3,151 passed, 0 failed, 1 skipped`)
75. `01707c5`: PR-28C — single-topic `PERF-6` `httpx/_models.py` `Response.text` & `_parse_content_type_charset()` hot paths — verified paired BEFORE/AFTER: `Response(json).text` `-66.0% (2.94x)` e2e / `-88.7% (8.87x)` `.text`, `Response(json; charset=utf-8).text` `-69.9% (3.33x)` e2e / `-86.4% (7.35x)` `.text`, `_parse_content_type_charset` `16.2x–40.8x` (`bb29579c` 3,915-case differential fuzzer 1st-try `VERDICT: APPROVE`; modified lines `35/35`+`28/28`=100% & `122/122`+`12/12`=100%; `3,155 passed, 0 failed, 1 skipped`)
76. `b2e9e2e`: PR-28D — single-topic `httpx/_client.py` RFC 9110 redirect header hygiene — strips `Content-Range`, `Content-MD5`, `Content-Digest`, and `Expect` on `POST`/`PUT`/`PATCH` -> `GET` redirects while preserving on `307`/`308` & `GET -> GET` (`1ea899e7` 1st-try `VERDICT: APPROVE`; modified lines 100% & `84/84`+`12/12`=100%; `3,205 passed, 0 failed, 1 skipped`)
77. `002ca57`: PR-29A — single-topic `httpx/_transports/wsgi.py` PEP 3333 & `python -O` parity with `ASGITransport` — rejects duplicate `start_response()` without `exc_info`, removes all bare `assert`s, validates `_parse_wsgi_status()`, and routes post-app `Exception`s through `raise_app_exceptions=False` (`1ea899e7` 1st-try `VERDICT: APPROVE`; entire `wsgi.py` `129/129`+`48/48`=100% & `242/242`+`8/8`=100%; `3,209 passed, 0 failed, 1 skipped`)
78. `474b1a8`: PR-29B — single-topic `httpx/_models.py` `python -O` safety — replaces all 3 bare `assert`s with `ValueError` in `Cookies.clear(path=...)` and `RuntimeError` polarity checks in `Request.read()`/`aread()` (`bb29579c` 1st-try `VERDICT: APPROVE`; modified lines 100% & `138/138`+`2/2`=100%; `3,217 passed, 0 failed, 1 skipped`)
79. `3ca60ea`: PR-29C — single-topic `httpx/_urls.py` `python -O` safety — replaces both bare `assert`s in `QueryParams.__init__` with explicit `TypeError` (`1ea899e7` 1st-try `VERDICT: APPROVE`; modified lines 100% & `41/41`=100%; `3,230 passed, 0 failed, 1 skipped`)
80. `5e06e69`: PR-30A — single-topic `httpx/_transports/default.py` `python -O` stream polarity guards — replaces bare `assert`s in `HTTPTransport` / `AsyncHTTPTransport` with fail-fast `RuntimeError` (`bb29579c` 1st-try `VERDICT: APPROVE`; modified lines 100% & `80/80`=100%; `3,234 passed, 0 failed, 1 skipped`)
81. `7db9c24`: PR-29D — single-topic `PERF-7` `httpx/_models.py` `Headers` hot paths — `Headers.__init__` (`dict`/`list` ASCII & wire-bytes), non-throwing `Headers.get()`, fast `Headers.copy()`, single-pass `Headers.__setitem__()`; verified paired BEFORE/AFTER: `Headers(dict)` `-35.5% (1.55x)`, `Headers(list_bytes)` `-32.5% (1.48x)`, `Headers.get()` `-37.4% (1.60x)`, `copy+setitem` `-25.2% (1.34x)`, `Request` `-23.4% (1.31x)`, `Response` `-32.8% (1.49x)` (`1ea899e7` 4,400-op differential fuzzer 1st-try `VERDICT: APPROVE`; modified lines `137/137`+`78/78`=100% & `157/157`=100%; `3,237 passed, 0 failed, 1 skipped`)
82. PR-30B (committing now): single-topic `httpx/_client.py` `python -O` response stream polarity guards — replaces bare `assert`s in `Client`/`AsyncClient._send_single_request()` with fail-fast `RuntimeError` + `request.stream` error cleanup (`bb29579c` 1st-try `VERDICT: APPROVE`; modified lines 100% & `102/102`+`4/4`=100%; `3,241 passed, 0 failed, 1 skipped`)
- **Upstream PR branches pushed to `github` fork (`origin/master` `e347fb5`)**: `upstream/harden-digest-auth` (`7d2405a`), `upstream/harden-multipart-headers` (`c9a1e27`), `upstream/harden-redirect-and-url-parsing` (`a06eb70`).

## Environment Notes
- Windows PowerShell 5.1: do NOT use `&&` separator; use `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`.
- `venv` installed cleanly via Aliyun PyPI mirror; all 44 pinned test/lint/type packages installed.
- Native test caveats on Windows: `test_download` hits `click 8.5.1` deprecation warning under `filterwarnings=["error"]`; `test_write_timeout[asyncio]` is Windows ProactorEventLoop loopback timing (`[trio]` passes). Never modify/weaken upstream tests!
- **HOST RESOURCE GUARD (2026-11-27 13:06, Mandatory)**: Host is at ~93% RAM / 100% CPU across 10 projects. Strictly single-process `pytest` (no xdist), max 1 heavy task (full pytest / mypy / coverage / benchmark) at a time queued through Director, small-scale benchmark parameters only, zero watchers/servers.
- **GIT PUSH POLICY (2026-11-27 17:39, Mandatory)**: After EVERY commit, Director runs `git push github ai-lab/httpx-hardening` (fork `hezhaoqian1/httpx`). NEVER `--force` push. NEVER push to `origin` (`encode/httpx`).

**Subagent Policy (2026-11-29)**: 每个角色一个长期会话，**不按时间轮换**；只有上下文吃紧、连续两轮零产出、角色换赛道这三种情况才换，换之前在 MEMORY.md 写交接。详见 `D:oss-labsSUBAGENT_POLICY.md`。
