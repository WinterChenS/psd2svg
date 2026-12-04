# PSD2SVG Docker 部署说明

把 [CyberAgent/psd2svg](https://github.com/CyberAgent/psd2svg) 跑在 Docker 里，并附带一个简单的
Web 页面：上传 PSD → 在线预览 → 下载 SVG / PNG。

```
psd2svg/
├── docker-compose.yml     # 一键构建 + 启动
├── .env.example           # 环境变量模板（复制成 .env 后按需修改）
├── .dockerignore          # 构建上下文裁剪
├── deploy/
│   ├── Dockerfile         # python:3.12-slim + fontconfig + 字体 + Chromium + psd2svg + FastAPI
│   ├── app.py             # Web 服务（FastAPI），负责上传/下载/任务清理
│   ├── fonts.py           # 字体导入（装到 fontconfig 系统目录 + fc-cache）
│   ├── textpatch.py       # 文字图层读写（改字后从 PSD 重转）
│   ├── worker.py          # 独立进程里跑 psd2svg 转换（SIGALRM 超时要求主线程）
│   └── static/index.html  # 单页前端
└── DEPLOY.md              # 本文档
```

## 前置要求

- Docker Engine 20.10+ 与 Docker Compose v2（`docker compose version` 可用）
- 构建镜像需要访问 apt/pip 源；无外网时先配好代理或用内网镜像源
- 运行内存建议 ≥ 4 GB：大 PSD 会同时解码多张位图，容器默认上限 16g（`PSD2SVG_MEM_LIMIT`）
- 磁盘：镜像约 1.5 GB（Noto CJK 占大头），任务结果在数据卷里按 `PSD2SVG_JOB_TTL_HOURS` 自动清理

## 快速开始

```bash
cd /home/winterchen/docker/psd2svg

# 可选：先生成 .env（端口、代理、资源上限都在里面）
cp .env.example .env

# 有代理（本机 mihomo 监听 127.0.0.1:7897）：默认就会用它
docker compose up -d --build

# 不用代理构建：显式置空 BUILD_PROXY
#   BUILD_PROXY= docker compose build
# 代理不在 127.0.0.1:7897：
#   BUILD_PROXY=http://<host>:<port> docker compose build

# 打开页面
xdg-open http://localhost:8080
```

> 构建使用 `network: host`，所以容器里的 `127.0.0.1:7897` 能直接命中宿主机代理。
> 如果你的代理不监听回环地址，把 `BUILD_PROXY` 换成容器可访问的地址即可。

启动后：

| 地址 | 说明 |
| --- | --- |
| http://localhost:8080/ | Web 操作页面 |
| http://localhost:8080/docs | 自动生成的 HTTP API 文档（Swagger） |
| http://localhost:8080/healthz | 健康检查 |

修改端口：`PSD2SVG_PORT=9000 docker compose up -d`（或写进 `.env`）。

验证与自检：

```bash
docker compose config -q                 # 语法 + 变量插值是否合法
curl -fsS http://localhost:8080/healthz  # {"status":"ok"}
curl -fsS http://localhost:8080/api/config   # 前端读取的当前配置
```

## 页面功能

- 拖拽 / 选择 `.psd`、`.psb`，或粘贴 PSD 直链 URL
- 选项：文字转原生 SVG 文本、保留形状图元、包含隐藏图层、嵌入字体（woff2）、写入图层名
- 高级：位图格式（webp/png/jpeg）、字体格式、字距偏移、文本框换行模式、PNG 预览 DPI
- 结果：SVG / PNG 两种预览，可下载 SVG、下载 PNG、复制直链
- **文字图层编辑**：转换后右侧列出 PSD 里的所有文字图层（名称、字体、字号、颜色、位置），
  直接改文字后点「应用修改」，服务会带着新文字重新转换一次，预览与下载同步更新；
  「还原」把某个图层恢复成 PSD 里的原始文字
- **字体导入**：上传 ttf/otf/ttc/otc/woff/woff2 后立即对后续转换生效，列表展示已导入的字体；
  PSD 里用到的字体如果缺失，对应文字图层会标红「字体缺失」
- 任务结果保存在 `/data/jobs/<uuid>/`，默认 24 小时后自动清理

### 字体

字体按 fontconfig 的规约安装到系统级字体目录 `/usr/local/share/fonts`（`/etc/fonts/fonts.conf`
本来就扫描它），然后跑 `fc-cache` 刷新，所以：

- 转换时的字体解析（PostScript 名 → 字体族）能命中新字体
- PNG 渲染用的 headless Chrome 也能立即用上它
- 不需要重建镜像；字体目录是 docker 卷 `psd2svg-fonts`，重建容器不丢

导入方式（页面上都能直接用）：

- **选择字体文件**：支持多选，一次传多个 ttf/otf/ttc/otc/woff/woff2
- **选择文件夹**：递归读取整个目录，**服务器按原目录结构保存**
  （fontconfig 是递归扫描的，所以子目录里的字体同样生效）
- **拖拽**：拖文件或整个文件夹进去都行，文件夹会递归展开

服务器端存成 `<字体目录>/<相对路径>`，例如选中一个目录上传后：

```
/usr/local/share/fonts/
├── 方正/兰亭黑/FZLTHK--GBK1-0.ttf
├── 思源/宋体/SourceHanSerifCN-Regular.ttf
└── psd2svg-fonts.json        # 导入索引，页面列表就是读它
```

路径会做安全处理：拒绝绝对路径和 `..`，放行中文与空格（空格等特殊字符替换成 `_`）。
删除单个字体后会清理变空的目录；也可以整个目录一起删。

页面上还会列出当前 PSD **缺哪些字体**（按使用图层数排序）。补齐字体后点「**重新渲染**」即可：
服务器用已保存的 PSD 重转一遍，**不需要重新上传文件**。

**为什么这很重要**：字体缺失时字形宽度和 Photoshop 不一样，而 `text-anchor="middle"` 是按行宽
重新居中的，所以多行文字、以及“文字层 + 描边/阴影层”这种上下叠放的图层会整体位移、看起来
像“图层错位”。装上字体后就是 Photoshop 自己的度量。

单文件上限 `PSD2SVG_MAX_FONT_MB`（默认 64MB），单次最多 `PSD2SVG_MAX_FONT_BATCH`
（默认 500）个文件，按 sha256 去重。

### 与 PSD「完全一致」的两个层级

页面上「3. 结果预览」的 **PNG 来源**下拉框切换两种导出：

| 来源 | 一致性 | 说明 |
| --- | --- | --- |
| **SVG 渲染**（默认） | 与页面预览 / 下载的 SVG 逐像素一致（实测 max diff = 0） | 反映导入字体、文字修改、转换选项；布局按 PSD 坐标重建 |
| **PSD 合成图** | 与 PSD 自带的合成图逐像素一致（实测每通道差 0） | Photoshop 保存文件时写进去的那张图，不经过任何重绘；因此不含字体导入/文字修改 |

需要「和 PSD 一模一样」就用 **PSD 合成图**；需要「改完字/换完字体后看效果」就用 **SVG 渲染**。

### 文字编辑是怎么生效的

文字不是改 SVG 里的 `<text>`，而是回写 PSD 的 EngineData（`EngineDict/Editor/Text`）
后再转换一次，因此字体、字号、颜色、字距、对齐、图层变换都保持不变，多段文字、
多色/多字号混排也按原样保留（同一个文字图层里逐字符继承原来的样式）。
注意：文本框里的文字变长后不会自动换行（`text_wrapping=none`），需要换行请自己加回车，
或者改用 `foreignobject` 模式。原 PSD 保存在任务目录里，所以任务被清理后就不能再改了。

## HTTP API 示例

```bash
# 上传并转换
curl -X POST http://localhost:8080/api/convert \
  -F "file=@design.psd" \
  -F "enable_text=true" \
  -F "embed_fonts=true" \
  -F "image_format=webp"

# 返回 JSON:
# {"job": {...}, "svg_url": "...", "download_svg_url": "...", "png_url": "..."}

# 下载
curl -o design.svg "http://localhost:8080/api/jobs/<id>/download/svg"
curl -o design.png "http://localhost:8080/api/jobs/<id>/png?dpi=300&download=true"

# 转换远端文件
curl -X POST http://localhost:8080/api/convert \
  -F "source_url=https://example.com/design.psd"

# 删除任务
# 用已保存的 PSD 重新渲染（换字体/改选项后不必重新上传）
curl -X POST "http://localhost:8080/api/jobs/<id>/render"

# PNG 有两个来源：
#   source=svg（默认）— 渲染我们重建的 SVG，与「下载 SVG」同图，跟随字体/文字修改
#   source=psd        — 直接取 PSD 里 Photoshop 自带的合成图，与 PSD 像素完全一致
curl -o design.png "http://localhost:8080/api/jobs/<id>/png?source=psd&dpi=300"

curl -X DELETE "http://localhost:8080/api/jobs/<id>"

# 列出任务里的文字图层（index/name/text/font/font_size/color/bbox/font_available）
curl "http://localhost:8080/api/jobs/<id>/text"

# 字体：列表 / 导入 / 删除单项 / 删除整个目录
curl "http://localhost:8080/api/fonts"

# 平铺导入
curl -X POST http://localhost:8080/api/fonts \
  -F "file=@FZLTHK--GBK1-0.ttf" -F "file=@SourceHanSansCN-Regular.otf"

# 保持目录结构导入（path 与 file 按顺序一一对应）
curl -X POST http://localhost:8080/api/fonts \
  -F "file=@方正/兰亭黑/FZLTHK--GBK1-0.ttf" -F "path=方正/兰亭黑/FZLTHK--GBK1-0.ttf" \
  -F "file=@思源/宋体/SourceHanSerifCN-Regular.ttf" -F "path=思源/宋体/SourceHanSerifCN-Regular.ttf"

curl -X DELETE "http://localhost:8080/api/fonts/<font_id>"
curl -X DELETE "http://localhost:8080/api/fonts/folder?path=方正/兰亭黑"

# 修改文字并重新转换（整组覆盖：只发与原始文字不同的图层，发空数组即全部还原）
curl -X POST "http://localhost:8080/api/jobs/<id>/text" \
  -H 'Content-Type: application/json' \
  -d '{"layers":[{"index":0,"text":"新的标题"},{"index":5,"text":"第二行\n第三行"}]}'

# 返回与 /api/convert 相同的结构，job.text_layers 里是修改后的结果
```

## 环境变量（`docker-compose.yml` 中均可覆盖）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
### Web 层 / 编排

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PSD2SVG_PORT` | `8080` | 宿主机端口 |
| `BUILD_PROXY` | `http://127.0.0.1:7897` | 构建时 apt/pip 代理，置空则不用 |
| `PSD2SVG_MEM_LIMIT` | `16g` | 容器内存上限（`mem_limit`） |
| `PSD2SVG_WORKERS` | `1` | 转换进程数，>1 可并行但要更多内存 |
| `TZ` | `Asia/Shanghai` | 容器时区（影响日志时间与任务 TTL 计算） |
| `LOG_LEVEL` | `INFO` | 日志级别（`DEBUG`/`INFO`/`WARNING`） |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 容器内监听地址与端口，一般不用改 |

### 上传、任务与字体

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PSD2SVG_MAX_UPLOAD_MB` | `0` | 单文件上传上限（MB），`0`＝不限，靠内存上限兜底；`.env.example` 里给了 `200` 的保守值 |
| `PSD2SVG_MAX_URL_MB` | `0` | 远端 PSD 直链下载上限，`0`＝不限 |
| `PSD2SVG_JOB_TTL_HOURS` | `24` | 结果保留时长 |
| `PSD2SVG_MAX_JOBS` | `200` | 最多保留任务数（超出删最旧） |
| `PSD2SVG_MAX_DPI` | `600` | PNG 预览最大 DPI |
| `PSD2SVG_FONT_DIR` | `/usr/local/share/fonts` | 导入字体的存放目录（fontconfig 系统字体目录） |
| `PSD2SVG_MAX_FONT_MB` | `64` | 单个字体文件上限 |
| `PSD2SVG_MAX_FONT_BATCH` | `500` | 单次最多导入的字体文件数 |

### 转换与资源上限

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PSD2SVG_TIMEOUT` | `1800` | 单次转换超时（秒）；psd2svg 库自身默认 180 |
| `PSD2SVG_MAX_FILE_SIZE` | `0` | psd2svg 自身文件大小上限（**字节**），`0`＝不限；psd2svg 库默认 2 GB |
| `PSD2SVG_MAX_LAYER_DEPTH` | `100` | 图层嵌套深度上限 |
| `PSD2SVG_MAX_IMAGE_DIMENSION` | `0` | 单张位图边长上限（px），`0`＝不限（库默认 16383，超出回落 PNG） |
| `PSD2SVG_MAX_TOTAL_PIXELS` | `0` | 所有解码位图的像素总数上限，`0`＝不限（库默认 2³⁰） |
| `PSD2SVG_MAX_OUTPUT_PIXELS` | `268435456` | 单张输出栅格图最大像素（2²⁸） |
| `PSD_TOOLS_MAX_ALLOC_BYTES` | `unlimited` | psd-tools 单次分配上限，整数（字节）或 `unlimited` |
| `PSD2SVG_EMBED_THRESHOLD_MB` | `24` | 位图总量低于此值时输出单文件 SVG（内联位图），否则给外置位图 + ZIP |
| `PSD2SVG_PREVIEW_MAX_PX` | `2400` | 生成 PNG 预览的最长边 |
| `PSD2SVG_EAGER_PREVIEW_PIXELS` | `25165824` | 转换期间预渲染预览的画布像素上限，超出改为按需渲染 |
| `PSD2SVG_EAGER_PREVIEW_MASK_MP` | `48` | 遮罩里位图总面积超过此值（MP）时跳过预渲染 |
| `PSD2SVG_RASTERIZER` | `browser` | SVG→PNG 渲染器：`browser`（headless Chromium）或 `resvg` |
| `PSD2SVG_RESVG_MASK_MP` | `8` | 用 resvg 时，遮罩位图超过此值（MP）直接报错而不是卡死 |
| `PSD2SVG_WEBP_EFFORT` | `0` | WebP 编码力度 0-6；0 最快，6 最省体积 |
| `PSD2SVG_WEBP_QUALITY` | libwebp 默认 | WebP 质量 1-100；只在设了 `PSD2SVG_WEBP_EFFORT` 时读取 |

也可以直接建一个 `.env` 文件（见 `.env.example`），compose 会自动读取；`docker compose config`
可以确认变量展开后的最终值。命令行的 `VAR=value docker compose up -d` 优先级高于 `.env`。

`.env.example` 给的是一套更保守的示例值（上传 200 MB、超时 300 秒、内存 4 GB），
复制成 `.env` 后这些值会**覆盖** `docker-compose.yml` 里的默认值。大文件场景（多 GB 的 PSB）
请把 `PSD2SVG_MAX_UPLOAD_MB`、`PSD2SVG_TIMEOUT`、`PSD2SVG_MEM_LIMIT` 按上表放回宽松值。

注意 `0` 在多数变量里表示「不限」，但 `PSD2SVG_MAX_DPI`、`PSD2SVG_WORKERS` 这类计数型变量不支持 0。

## 反向代理与访问控制

本服务没有认证，公网暴露前必须加一层访问控制。Nginx（HTTP Basic Auth + 放宽上传体积）：

```nginx
server {
    listen 443 ssl http2;
    server_name psd.example.com;

    client_max_body_size 2g;          # 与 PSD2SVG_MAX_UPLOAD_MB 保持一致或略大
    proxy_read_timeout 1800s;         # 不小于 PSD2SVG_TIMEOUT
    proxy_send_timeout 1800s;

    location / {
        auth_basic "psd2svg";
        auth_basic_user_file /etc/nginx/.htpasswd;
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_http_version 1.1;
    }
}
```

Caddy 更短：

```
psd.example.com {
    basic_auth {
        alice $2a$14$<bcrypt-hash>
    }
    reverse_proxy 127.0.0.1:8080
    request_body {
        max_size 2GB
    }
}
```

只想内网使用就绑回环地址，不要 `-p 0.0.0.0:8080:8000`：

```yaml
ports:
  - "127.0.0.1:${PSD2SVG_PORT:-8080}:8000"
```

## 运维

```bash
docker compose ps                 # 状态（healthy 表示正常）
docker compose logs -f web        # 实时日志
docker compose restart web        # 重启
docker compose down               # 停止（保留数据卷）
docker compose down -v            # 停止并删除数据卷（清空所有任务和已导入字体）

# 手动清空转换结果
docker compose exec web sh -c 'rm -rf /data/jobs/*'

# 重新构建（例如仓库更新后）
git -C /home/winterchen/docker/psd2svg pull
docker compose up -d --build
```

镜像信息：

```bash
docker images psd2svg-web:0.15.0
```

日志只写到容器 stdout（默认 json-file 驱动，未限制大小）。长期运行建议在
`docker-compose.yml` 里给服务加日志轮转：

```yaml
    logging:
      driver: json-file
      options:
        max-size: "20m"
        max-file: "5"
```

### 升级与回滚

```bash
git -C /home/winterchen/docker/psd2svg pull
docker compose up -d --build      # 数据卷保留，任务与字体不受影响
docker compose ps                 # 等 healthy 再放流量
```

回滚到旧镜像需要提前打标签，因为 `image: psd2svg-web:0.15.0` 是固定 tag，重建会直接覆盖：

```bash
docker tag psd2svg-web:0.15.0 psd2svg-web:rollback-$(date +%Y%m%d)   # 升级前执行
docker tag psd2svg-web:rollback-20260101 psd2svg-web:0.15.0          # 回滚
docker compose up -d --no-build
```

转换结果不受版本影响地复用没有意义：升级后请对旧任务点「重新渲染」，或直接重新上传。

### 数据与备份

两个具名卷，都在 Docker 的卷目录下（`docker volume inspect psd2svg_psd2svg-data`）：

| 卷 | 挂载点 | 内容 | 需要备份 |
| --- | --- | --- | --- |
| `psd2svg-data` | `/data` | `jobs/<uuid>/`：上传的 PSD、生成的 SVG/PNG、任务元数据 | 通常不需要（临时结果） |
| `psd2svg-fonts` | `/usr/local/share/fonts` | 导入的字体文件 + `psd2svg-fonts.json` 索引 | **需要**，否则重建后要重新导入 |

```bash
# 备份字体（含索引）
docker run --rm -v psd2svg_psd2svg-fonts:/src:ro -v "$PWD":/backup alpine \
  tar czf /backup/psd2svg-fonts-$(date +%F).tgz -C /src .

# 恢复
docker run --rm -v psd2svg_psd2svg-fonts:/dst -v "$PWD":/backup alpine \
  tar xzf /backup/psd2svg-fonts-2026-01-01.tgz -C /dst
docker compose restart web        # 重启后重新 fc-cache 并读索引
```

迁移到另一台机器：把仓库目录、`.env` 和字体备份拷过去，`docker compose up -d --build`，
再按上面的步骤恢复字体的那个卷即可。

## 说明与限制

- 文本渲染依赖容器内字体。镜像已装 DejaVu、Liberation（Arial/Times 等度量替代）、
  Noto Core、Noto CJK；PSD 里用了特殊商业字体时，预览字形会被替换，可通过
  “嵌入字体”选项尽量保真（仍要求容器里存在该字体）。
- 不支持的特性（角度渐变、斜面/浮雕滤镜等）见上游
  [Limitations](https://psd2svg.readthedocs.io/en/latest/limitations.html)。
- 文本框换行仅 `foreignobject` 模式支持，且该模式只在浏览器里生效，resvg 栅格化不支持。
- **PNG 由 headless Chromium 渲染**（默认），和页面里的 SVG 预览完全一致。
  resvg 保留为回退（`PSD2SVG_RASTERIZER=resvg`），但它有个致命慢点：遮罩里的位图会
  按原始像素尺寸对每个遮罩元素单独栅格化。实测同一个 3.3GB 文件的 1700×800 预览：
  resvg **280 秒**（CPU 100%），Chromium **4 秒**。遮罩位图超过
  `PSD2SVG_RESVG_MASK_MP`（默认 8MP）时直接就报错让你换渲染器，而不是卡几分钟。
- 转换时间主要花在 WebP 编码上。`PSD2SVG_WEBP_EFFORT`（默认 `0`）控编码力度：
  3.3GB 文件实测 0 → 10.5s，4（libwebp 默认）→ 17s，体积只差 15%。
- 默认只跑 1 个转换进程：psd2svg 自身的超时用 `SIGALRM`，必须在主线程，因此转换被放进
  独立进程（`worker.py`），Web 服务不会被阻塞。
- **不要把本服务直接暴露到公网**：它没有认证，只有上传大小与转换资源限制。需要公开时
  请在前面加 Nginx/Caddy 的 Basic Auth 或内网访问控制。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| 构建卡在 apt/pip | 代理没生效：确认 `BUILD_PROXY`，以及代理监听地址；`docker compose build --no-cache` 重试 |
| 页面能开但转换 500 | `docker compose logs -f web` 看 worker 栈；多为异常/超大 PSD |
| 转换 504 | 调大 `PSD2SVG_TIMEOUT`（注意 compose 里已映射） |
| 导出 PNG 要等好几分钟 / CPU 100% | 用的是 resvg。确认 `PSD2SVG_RASTERIZER=browser`，且镜像里装了 Playwright（`docker compose exec web python -c "import playwright"`） |
| 转换本身慢 | 调低 `PSD2SVG_WEBP_EFFORT`（默认已是 0）；或改用 `image_format=png` 看是否更快 |
| 大文件被 413 | 调大 `PSD2SVG_MAX_UPLOAD_MB`，并同步检查 `PSD2SVG_MAX_FILE_SIZE` |
| 文字变方块 | 缺字体：在页面「5. 字体」里导入对应字体文件即可，不用重建镜像 |
| 文字位置/宽度和 PS 不一致，多层叠在一起会错位 | 同上：PSD 的字体没装。文字图层列表里会标「字体缺失」；补齐后点「重新渲染」 |
| 形状图层（按钮、圆角矩形）整体偏移 | 已修：`Trnf` 只有平移时不再重复应用变换。升级后需重新渲染一次 |
| 同一位置重叠的两个文字图层（如正文+描边/阴影）互相错位 | 已修：Photoshop 的「手动字距」是**字符前**间距，段首字符的字距以前被忽略了，整行因此偏移（实测 21px）。升级后重新渲染即可 |
| 字体导入报“字体目录不可写” | 检查 `psd2svg-fonts` 卷挂载到 `/usr/local/share/fonts` 的权限 |
| 下载的 SVG 打开后位图缺失 | 「下载 SVG」默认给单文件版（位图内联）；外置位图版请下载 ZIP 解压后再打开 |
| 内存不足 / 容器被 OOM kill | 调大 `PSD2SVG_MEM_LIMIT`，或调小 `PSD2SVG_MAX_OUTPUT_PIXELS`、上传大小 |
