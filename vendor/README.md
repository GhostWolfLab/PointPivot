# 前端第三方资源（离线自带）

本目录存放从 CDN 换成**本地自带**的前端库，服务器不联网也能正常显示界面。

| 文件 | 版本 | 许可证 | 用途 |
|------|------|--------|------|
| `bootstrap/bootstrap.min.css` | 5.3.3 | MIT | 布局、组件样式 |
| `bootstrap/bootstrap.bundle.min.js` | 5.2.3 | MIT | Modal / Toast / Collapse 等交互组件 |
| `bootstrap/bootstrap-icons.min.css` + `bootstrap/fonts/*` | 1.11.3 | MIT | 图标字体 |

说明：

- 通过 `/static/vendor/...` 访问（`app/main.py` 里单独挂载了 `vendor/` 目录，并排在 `/static` 之前）。
- Bootstrap JS 是 5.2.3，CSS 是 5.3.3；本系统只用到 Modal、Toast、Collapse，
  两个小版本之间这些 API 没有变化。
- 图表不再依赖 Chart.js：净值曲线由仓库内的 `static/chart-lite.js`（自写，约 150 行）
  绘制，只实现模板用到的折线图能力。
- 字体也全部走系统字体（`--font-sans` / `--font-mono`），不再请求 Google Fonts。

升级方式：把新版本的对应文件覆盖到这里即可，无需改模板（模板只引用路径）。
