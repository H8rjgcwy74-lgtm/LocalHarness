# 发布 zip 的 README 约定 / README rule for release zips

仓库根目录的 `README.md` / `README_EN.md` 是 GitHub 门面版：带居中头部、主界面截图和深浅色架构图，参考图在 `assets/readme/`。

**发布用源码 zip 里不要放这一版。** zip 内应使用本目录的轻量版：

- `README_light.md` → 打包为 zip 内的 `README.md`
- `README_EN_light.md` → 打包为 zip 内的 `README_EN.md`

原因：zip 是给人解压后离线看的，不需要 hero 截图与 SVG 架构图；同时也避免把 `assets/readme/` 打进分发包（约 560 KB）。

## 打包时

1. 源码放进 zip 顶层目录 `LocalHarness/`（与现有 release 包一致）；
2. 用 `packaging/README_light.md` 覆盖 `LocalHarness/README.md`，`packaging/README_EN_light.md` 覆盖 `LocalHarness/README_EN.md`；
3. **不要**把 `assets/readme/` 拷进 zip；
4. 其余文件按 `.gitignore` 之外的跟踪文件原样打包。

## 维护

轻量版以「无图片、纯文本」为准。功能/用法有变化时，同步改这两个文件的正文（可从根 README 对应章节拷贝，去掉 HTML 头部、hero、架构图与对比表即可）；不要把它换回带图版本。
