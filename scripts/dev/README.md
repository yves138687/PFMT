# PFMT 本地开发脚本

本目录放本地部署、开发与自检脚本，不承载业务代码。脚本默认使用 PowerShell 7，并以 `conda run -n pfmt-py312` 调用后端工具，避免污染系统 Python 或其他 conda 环境。

## 首次准备

```powershell
pwsh ./scripts/dev/bootstrap_dev.ps1 -CreateLocalEnvFile
```

该命令会：

- 按 `scripts/dev/environment.yml` 创建 `pfmt-py312`
- 按 `.env` 中的 `PFMT_STORAGE_ROOT` 创建存储根目录、数据库目录、密文对象目录、临时目录、预览目录、备份目录和日志目录
- 可选从 `.env.example` 生成本机 `.env`

`.env` 只能保留在本地，不允许提交真实密钥。

前后端配置在进程启动时隔离：后端按原方式读取根目录 `.env` 和后端配置；前端只导入 `scripts/dev/web-environment.json` 的 `public` 白名单，包括 `PFMT_WEB_HOST`、`PFMT_WEB_PORT` 和当前使用的 `VITE_*` 配置。新增前端配置时需要同步更新白名单；这些配置必须可以公开，不能存放密钥。

`start_web.ps1` 在安装依赖及运行 npm/pnpm 时，仅传递白名单中的系统运行变量和前端配置；执行结束或失败后恢复调用进程的环境。直接运行 `npm run dev/build/typecheck`、`npm test` 或 `npm run test:watch` 时，也通过 `web/scripts/run-web.mjs` 为实际工具进程建立相同的隔离环境。后端 `PFMT_*` 配置、第三方凭据和 `NODE_OPTIONS` 不会传给 Vite、类型检查器或 Vitest。请使用这些入口，直接调用 `npx vite` 等命令会绕过隔离。

前端 `web/.env*` 只放前端配置，后端密钥只放根目录或 `server/.env`。这项隔离限制环境变量继承，不提供文件系统沙箱；前端工具仍以当前系统用户的文件权限运行。已有开发服务需要停止并重新启动才能生效，已泄露凭据仍需单独轮换。

## 本地启动

```powershell
scripts\dev\start_all.bat
pwsh ./scripts/dev/start_all.ps1
# 仅本机，不启动内网穿透
scripts\dev\start_all.bat --local-only
# 复用现有 dist，跳过重新构建
scripts\dev\start_all.bat --skip-build
# 单独构建前端并启动/重载 Nginx
pwsh ./scripts/dev/start_nginx.ps1
```

`start_all.bat` 调用 `start_all.ps1`，依次检查或启动后端、执行隔离环境下的 `npm run build`、启动/重载 Nginx、验证页面和 `/api` 代理，最后启动内网穿透。已就绪的后端和同配置 frpc 会复用；Nginx 会重载配置。流程出错时不继续启动穿透。`--dry-run` 仅显示启动计划，不构建或启动服务。服务在后台运行，关闭启动终端不会停止它们。

`--local-only` / `--no-frpc` 仅跳过启动穿透，不会停止此前已经运行的 frpc。

默认 Nginx 目录为 `D:\software\nginx-1.28.3`，监听 `127.0.0.1:5173`，静态目录为项目 `web/dist`，`/api` 保留路径前缀代理到 `127.0.0.1:8000`。模板位于 `nginx-pfmt.conf.template`；写入配置前先检查语法，已有配置变动时自动备份。可通过 `-NginxRoot` 指定其他安装目录。

穿透沿用 `D:\software\frp_0.62.1_windows_amd64\frpc-pfmt-vite.toml`，不修改其中已有映射。文件名中的 vite 是历史名称，PFMT 的本机 5173 端口现由 Nginx 服务。`start_frpc_vite.ps1` 保留为兼容入口，转调 `start_frpc.ps1`；穿透启动前检查该端口确实返回 PFMT 的 Nginx 页面。

Nginx 日志在安装目录的 `logs`，脚本启动的后端输出为 `logs/pfmt-backend.stdout.log` 和 `logs/pfmt-backend.stderr.log`；穿透输出在 FRP 目录的 `pfmt-frpc.stdout.log`、`pfmt-frpc.stderr.log`。前端更新后重新运行一键脚本即可构建并发布。停止 Nginx：在其目录执行 `nginx.exe -s quit`。

`start_web.ps1` 仅用于需要热更新的本机开发，不在一键部署中调用。Nginx 已使用 5173 时，开发服务改用其他端口，例如 `pwsh ./scripts/dev/start_web.ps1 -HostName 127.0.0.1 -Port 5174`，不要把穿透连接到开发端口。

## 测试与自检

```powershell
pwsh ./scripts/dev/run_tests.ps1
pwsh ./scripts/dev/self_check.ps1
pwsh ./scripts/dev/self_check.ps1 -RunApi
```

默认自检只验证环境文件、合同和目录约束。`-RunApi` 会按 `tests/contracts/phase1_api_contract.md` 的第一阶段合同尝试调用登录、配置、目录树、上传加密和 Markdown 查看接口。
