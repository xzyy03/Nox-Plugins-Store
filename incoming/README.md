开发者由 Nox 插件开发端提交插件的目录。

流程：
1. 开发端 App 用开发者自己的 GitHub 身份 fork 本仓库
2. 把 .zip 提交到 fork 的 incoming/
3. 向本仓库开 PR
4. 维护者合并后，工作流校验包内 plugin.json 并写入 index.json

校验不通过时不会入库，原因写入 state/rejected.json。
