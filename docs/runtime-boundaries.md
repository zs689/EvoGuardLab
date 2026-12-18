# 服务边界与升级说明

## 代码放在哪里

| 目录 | 职责 | 调用示例 |
| --- | --- | --- |
| ai-service/api | HTTP、身份绑定、请求分派和启动配置 | app.py 把请求交给路由 |
| ai-service/evoguard/application | 组织用例和读模型 | experiments.py 供同步请求和作业共用，evaluation_status.py 读取已发布的评测 |
| ai-service/evoguard/domain | 不依赖数据库、网络和 Web 的判定 | detection.py 排序词法检测步骤，skill_evidence.py 从轨迹提取证据，skill_promotion.py 核对晋升资格 |
| ai-service/evoguard/infrastructure | 访问存储、验签和子进程 | security_events.py 分开记录检测与实际后果，jwt_auth.py 生成验签函数 |

已有的 security、skills、skill_synthesis 等模块保留调用入口。词法管线依次处理净化文本、拼音、解码视图和隐藏字符，解码视图按检测码去重。需要模型的语义判断仍由上层按配置调用。

Skill 是需要独立验证的声明式策略。Tool 是有身份、参数和副作用契约的执行单元。合成 Skill 不授予新的执行权限。企业模式禁止动态 Python 工具测试、注册和重载。离线 demo 的 Python 合成功能仍在宿主进程执行代码，只能使用可信源码。独立的代码沙箱需要 Docker。

## 升级企业服务

默认离线安装保持标准库运行。手动部署企业服务时执行 `python -m pip install ".[enterprise]"`。Compose 通过根 Dockerfile 的构建参数安装相同依赖。容器端口统一为 8770，Nginx 对外端口仍为 18080。请在受信网络中部署并在外层终止 TLS。

* 使用 `AGENTLAB_MODE=enterprise`。未选择 JWT 时，继续使用静态 API 令牌与身份映射。
* 设置 `EVOGUARD_AUTH_MODE` 后，只有 Bearer JWT 能通过身份校验。验签配置缺失会阻止启动。签名、过期时间、签发者、受众、主体和租户都要通过校验。令牌提供 `sub`、`tenant_id` 和可选的字符串数组 `roles`。
* Compose 使用 `jwt_hs256`。配置至少 32 字节的随机密钥 `EVOGUARD_JWT_SECRET` 和签发者 `EVOGUARD_JWT_ISSUER`。默认受众为 `evoguard-api`。认证方应为此服务单独签发令牌。
* 手动使用 `jwt_rs256` 时，配置 `EVOGUARD_OIDC_ISSUER`、显式 HTTPS 地址 `EVOGUARD_JWKS_URL` 和 `EVOGUARD_JWT_AUDIENCE`。原有标准库 JWT 模块保留给离线用例。
* Compose 还需要 `POSTGRES_PASSWORD` 和独立的应用密码 `EVOGUARD_PG_PASSWORD`。应用密码直接用于连接 URI，建议只用随机的英数字、下划线和短横线。数据库初始化脚本仅在新卷运行。已有数据库先同步更新 evoguard_app 角色密码，保留现有卷。应用数据卷挂载点从 /data 改为 /app/data，已有卷需确认 UID 10001 有读写权限。
* 用 `docker compose -f deploy/docker-compose.yml config --quiet` 检查配置。启动后用带令牌的请求检查 /api/ready 中的依赖状态。容器本身的探针只验证未认证访问 /api/live 会返回 401。

## 评测与制品

默认权重位于 `models/light_classifier_weights.json`，随 wheel 分发以支持离线运行。部署时可将只读模型挂载到独立的版本路径，设置 `EVOGUARD_LIGHT_WEIGHTS` 后滚动重启。模型按路径缓存。评测和推理使用同一选项，覆盖文件必须保留训练切分信息。

训练和基准入口保留在源码树中，镜像使用显式复制清单。在线实验接口依赖 sim。阈值 v1 和已校准的 v2 分开保留以复现实验。评测临时输出使用 experiments/local/，检查临时输出使用 docs/review-remediation/probes/local/。缓存由各评测在本地重新生成，首次运行可能发生模型调用。历史结果、门禁读取的报告和原始测量仍可追溯。
