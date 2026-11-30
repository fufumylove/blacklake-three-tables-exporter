/* Local server-side CAD parsing. Input files never execute JavaScript. */
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const [kind, input, output, resultPath] = process.argv.slice(2);
const vendor = path.resolve(__dirname, '../../static/vendor/shared-files');
const result = value => fs.writeFileSync(resultPath, JSON.stringify(value));

async function parseRhino(buffer) {
  // Reuse the pinned upstream worker verbatim, including blocks, transforms,
  // materials and missing-object warnings. Only the Worker messaging is adapted.
  const library = fs.readFileSync(path.join(vendor, 'three/loaders/3DMLoader.js'), 'utf8');
  const start = library.indexOf('function Rhino3dmWorker() {');
  const end = library.lastIndexOf('export { Rhino3dmLoader };');
  if (start < 0 || end < start) throw Error('三维解析组件不完整，请联系管理员。');
  const warnings = [];
  const data = await new Promise((resolve, reject) => {
    const context = {
      rhino3dm: require(path.join(vendor, 'rhino/rhino3dm.js')),
      console, Uint8Array, ArrayBuffer, Math, Promise,
      self: {postMessage: message => {
        if (message.type === 'warning') warnings.push(message.data);
        else if (message.type === 'decode') resolve(message.data);
        else if (message.type === 'error') reject(Error('3DM 无法解析，可能文件已损坏。'));
      }},
    };
    vm.createContext(context);
    vm.runInContext(library.slice(start, end) + '\nRhino3dmWorker();', context);
    const bytes = buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.byteLength);
    context.onmessage({data:{type:'init',libraryConfig:{wasmBinary:fs.readFileSync(path.join(vendor,'rhino/rhino3dm.wasm'))}}});
    context.onmessage({data:{type:'decode',id:1,buffer:bytes}});
  });
  if (!data.objects?.some(o => o.geometry?.data?.attributes?.position?.array?.length)) {
    throw Error('此 3DM 缺少可显示的模型数据，请在 Rhino 中生成显示网格后保存，或补充 GLB 预览。');
  }
  return {data, warnings};
}

async function main() {
  const buffer = fs.readFileSync(input);
  let message = '';
  if (kind === 'rhino-scene') {
    const parsed = await parseRhino(buffer);
    fs.writeFileSync(output, JSON.stringify(parsed));
    if (parsed.warnings.length) message = '部分模型对象或资源无法显示，请下载原文件核对，或补充完整 GLB 预览。';
  } else if (kind === 'step-scene') {
    const occt = await require(path.join(vendor,'occt/occt-import-js.js'))();
    const parsed = occt.ReadStepFile(new Uint8Array(buffer), {linearUnit:'millimeter',linearDeflectionType:'bounding_box_ratio',linearDeflection:0.001,angularDeflection:0.5});
    if (!parsed.success || !parsed.meshes?.length) throw Error('模型未包含可显示的实体，或 STEP 文件已损坏。');
    for (const mesh of parsed.meshes) {
      if (!mesh.attributes?.position?.array?.length || !mesh.index?.array?.length) throw Error('模型存在无法显示的零件，请补充完整 GLB 预览。');
    }
    fs.writeFileSync(output, JSON.stringify(parsed));
  } else if (kind === 'glb') {
    if (buffer.length < 20 || buffer.toString('ascii',0,4) !== 'glTF' || buffer.readUInt32LE(4) !== 2 || buffer.readUInt32LE(8) !== buffer.length) throw Error('补充 GLB 文件已损坏或格式不受支持。');
    const length = buffer.readUInt32LE(12);
    if (buffer.toString('ascii',16,20) !== 'JSON' || 20+length>buffer.length) throw Error('GLB 缺少有效模型描述。');
    const model = JSON.parse(buffer.toString('utf8',20,20+length).trim());
    if (!model.meshes?.some(m=>m.primitives?.length)) throw Error('GLB 未包含可显示的模型内容。');
    fs.copyFileSync(input, output);
  } else {
    throw Error('不支持的后台三维解析类型。');
  }
  result({ok:true,message});
}
main().catch(error=>{
  try {fs.unlinkSync(output);} catch {}
  result({ok:false,message:/[\u4e00-\u9fff]/.test(error.message)?error.message:'三维文件无法解析，可能已损坏或资源不足，请下载检查或补充预览文件。'});
  process.exitCode=1;
});
