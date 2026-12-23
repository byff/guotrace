## 本项目在原版基础上新增了一些个人定制功能。由于新增代码主要由 AI 辅助生成，尚未经过充分的系统测试，可能存在未知 Bug。
## 特别感谢原作者的无私分享与开源贡献，使用前建议做好备份，并在遵循原项目许可的前提下使用和修改。

<div align="center">
  <img src="custom_components/guotrace/brand/icon.png" width="72" alt="裹迹">
  <h1>裹迹 · GuoTrace</h1>
  <p>全家的包裹放在一张地图上。出门前看取件码，快递到站让音箱提醒。</p>
  <p><a href="docker/README.md#安装"><b>部署 Docker</b></a>　·　<a href="docker/DOCS.md"><b>HAOS 应用（实验）</b></a>　·　<a href="docker/README.md#接入说明"><b>接入 Home Assistant</b></a>　·　<a href="docker/automation.md#选一个蓝图"><b>设置提醒</b></a>　·　<a href="docs/start.md">原集成版</a></p>
</div>

支持 **菜鸟、淘宝、京东、拼多多、丰巢、小米快递** 多账号汇总，可按状态筛选、关注单件、添加备注和隐藏包裹。取件码、轨迹及送达预估取决于平台返回的数据。


<p align="center">
  <a href="docker/automation.md#打开地图"><img src="docker/sidebar-example.png" width="820" alt="HA 侧边栏地图，左侧显示城市路线，右侧列出待取、派送和运输中的包裹"></a><br>
  <sub>Docker 版接入 Home Assistant 后的侧边栏，图中均为虚构包裹　·　<a href="docker/guide/parcels.png">查看独立网页版</a></sub>
</p>

## 版本对照

| | [Docker 独立版 0.3.0](docker/README.md) | [原 HA 集成版 0.11.15](docs/start.md) |
| --- | --- | --- |
| 适合谁 | 有 NAS 或常开主机，想用手机或电脑直接查件 | 已经在 HA 里使用原版卡片和自动化 |
| 优点 | 可独立运行，HA 重启时仍能查件。可选装只读连接器 | 通过 HACS 安装，无需容器。支持私人备注、取件工具和原版蓝图 |
| 限制 | 需要 Docker Compose 或支持应用商店的 HAOS，网页登录额外占用内存。共用访问码的人可见所有账号 | **已停止维护**。登录和同步依赖 HA 环境，平台改动可能导致失效 |
| 在 HA 中识别 | **裹迹 Docker** · `guotrace_bridge` | **裹迹** · `guotrace` |

## 安装

### Docker 独立版

1. 选一种方式启动。NAS 或常开主机用 [Docker Compose](docker/README.md#安装)，只有 HAOS 可以试用 [应用商店安装](docker/DOCS.md)。在裹迹网页添加账号后，就能查件和[检查更新](docker/README.md#检查更新)。
2. 想接入 HA，在网页打开 **账号管理 → 接入 HA**。下载连接器，生成只读令牌，然后按[接入图解](docker/README.md#接入说明)填写地址和令牌。**需要地图、取件码或逐件提醒时，先勾选明细。**

已有用户可直接看 [Docker 升级](docker/automation.md#升级) 或 [从原集成迁移](docker/README.md#从原集成迁移)。原集成的自动化需要用 Docker 版蓝图重建。

<details>
<summary><b>原 HA 集成版</b>　展开 HACS 安装按钮、旧卡片和原版蓝图</summary>

仅用于原 HA 集成版。Docker 用户请在自己的 Docker 网页下载连接器。

<p>
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=bilezhou&amp;repository=homeassistant-guotrace&amp;category=integration"><img src="assets/add-hacs.svg" width="160" alt="一键添加到 HACS"></a>
  <a href="https://my.home-assistant.io/redirect/config_flow_start/?domain=guotrace"><img src="assets/add-guotrace.svg" width="160" alt="一键添加裹迹集成"></a>
</p>

在 HA 2025.1.0 或更新版本中，先从 HACS 下载 GuoTrace，重启 HA，再添加「裹迹」。优先使用 Cookie，扫码仅供实验，丰巢使用短信验证。[安装图解](docs/start.md) · [登录与排查](docs/troubleshooting.md) · [恢复侧边栏](docs/dashboard.md#侧边栏没有裹迹)

原版卡片资源为 `/guotrace/guotrace-card.js?v=0.11.15`。[每人一张取件卡](docs/dashboard.md#每人一张取件卡) · [实体明细](docs/entities.md) · [原版自动化教程](docs/automation.md)

[导入原版动态提醒](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fbilezhou%2Fhomeassistant-guotrace%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fguotrace%2Fparcel_updates.yaml) · [导入原版数量提醒](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fbilezhou%2Fhomeassistant-guotrace%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fguotrace%2Fpickup_reminder.yaml)

</details>

## 使用

| 想做什么 | Docker 版操作 |
| --- | --- |
| 看快递到哪了 | [侧边栏地图](docker/automation.md#打开地图)里点包裹定位，点「查看物流」读摘要 |
| 取件码只在短信或其他 App 里 | 在 Docker 网页点「查看物流 → [补录取件码](docker/README.md#补录取件码)」，可按取件码或驿站搜索 |
| 用手机收取件提醒 | [新增待取件提醒](docker/automation.md#新增待取件提醒)选「待取件」传感器，数量增加时通知 |
| 让小爱播报或只跟踪几件 | [包裹动态提醒](docker/automation.md#包裹动态提醒)选「全部包裹」传感器，按账号或关注范围筛选 |
| 在首页放一张紧凑卡片 | [复制卡片配置](docker/README.md#把卡片放上仪表盘)，设置固定高度 |

## 常见问题

**需要登录两次吗？** 使用 Docker 版时，快递账号只在 Docker 授权。HA 读取其缓存，无需再添加购物账号。平台撤销授权后仍需本人重新登录。

**看到账号提示就要重新扫码吗？** 先切换到对应账号。临时令牌更新未完成时可等下一轮同步。限流、验证和登录过期请按[账号状态说明](docker/README.md#账号状态)分别处理。

**为什么 HA 只有数字，或看不到取件码？** 先看 Docker 网页是否有码，再检查令牌是否包含明细。已有明细令牌无需重建。[排查步骤](docker/README.md#常见问题)

**为什么提醒有延迟？** Docker 默认每 30 分钟同步平台，HA 每分钟读取缓存。首次读取和恢复连接不补发历史。[提醒排查](docker/automation.md#提醒排查)

仅在可信局域网使用。请勿公开访问码、令牌、Cookie、真实取件码或未打码的截图。

[Docker 更新日志](docker/CHANGELOG.md) · [原集成更新日志](CHANGELOG.md) · [隐私与安全](SECURITY.md) · [开发文档](CONTRIBUTING.md)

基于 [O96u/ParcelHelper](https://github.com/O96u/ParcelHelper) 及其非官方 Android 移植版二次开发。[来源与致谢](NOTICE.md) · [GPL-3.0-only](LICENSE)

<details>
<summary>☕ 请我喝杯咖啡</summary>

<p align="center">
  <img src="assets/coffee.jpg" width="200" alt="微信自愿支持裹迹"><br>
  <sub>如果裹迹帮你少跑了几趟驿站，欢迎请我喝杯咖啡。感谢支持！</sub>
</p>

</details>
