# 共享文件库三维预览依赖

资源随工具站部署，运行时不使用 CDN。业务文件由带权限校验的接口读取，不上传到在线预览平台。

- Three.js 0.180.0：MIT，包含 OrbitControls、Rhino3dmLoader、GLTFLoader 及递归依赖 EXRLoader、fflate、BufferGeometryUtils。
- rhino3dm 8.17.0：MIT，JavaScript / WebAssembly；由服务器 Node 调用，复用固定版本 Rhino3dmLoader 的解析逻辑；浏览器仅还原场景。
- occt-import-js 0.0.23：LGPL-2.1，含 Open CASCADE 对应许可及例外声明；在独立服务器进程中解析 STEP。

完整许可证随包保留。`manifest.json` 记录 npm 发布包 URL、SHA-512 integrity 与部署文件 SHA-256；下载时已校验发布包，回归测试校验文件及静态模块依赖闭包。未修改上游库。

上游源码与构建说明：

- https://github.com/mrdoob/three.js/tree/r180
- https://github.com/mcneel/rhino3dm
- https://github.com/kovacsv/occt-import-js

升级时重新核对许可证、完整模块依赖和 integrity，再更新 manifest，执行共享文件库测试并在浏览器中验证真实 3DM / STEP / GLB。不要只替换一个 loader 文件。
