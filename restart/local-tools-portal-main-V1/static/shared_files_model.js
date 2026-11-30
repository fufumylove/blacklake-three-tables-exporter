import * as THREE from 'three';
import {OrbitControls} from './vendor/shared-files/three/controls/OrbitControls.js';
import {Rhino3dmLoader} from './vendor/shared-files/three/loaders/3DMLoader.js';
import {GLTFLoader} from './vendor/shared-files/three/loaders/GLTFLoader.js';

export async function mount(host, kind, url, message) {
  message('后台解析已完成，正在显示三维模型。');
  const response = await fetch((globalThis.PortalMount?.request || (value => value))(url), {cache:'no-store', credentials:'same-origin'});
  if (!response.ok) throw Error('模型不可读取或权限已变更，请刷新页面。');
  const payload = ['rhino-scene','step-scene'].includes(kind) ? await response.json() : await response.arrayBuffer();
  const manager = new THREE.LoadingManager();
  // Uploaded model textures must be embedded; never fetch arbitrary external URLs.
  manager.setURLModifier(resource => {
    if (resource.startsWith('data:') || resource.startsWith('blob:') || resource.startsWith('/static/vendor/shared-files/')) return resource;
    throw Error('模型引用了外部资源，请嵌入贴图后重新保存预览文件。');
  });
  let object, loader, disposed = false, renderer, controls, resize, timer;
  const cleanup = () => {
    disposed = true; cancelAnimationFrame(timer); loader?.dispose?.(); resize?.disconnect(); controls?.dispose();
    object?.traverse(o => {
      o.geometry?.dispose();
      const materials = Array.isArray(o.material) ? o.material : o.material ? [o.material] : [];
      for (const material of materials) {for (const value of Object.values(material)) if(value?.isTexture)value.dispose();material.dispose();}
    });
    renderer?.dispose(); renderer?.forceContextLoss(); host.replaceChildren();
  };
  try {
    const parse = async () => {
      if(kind==='rhino-scene') {
        loader=new Rhino3dmLoader(manager);
        loader.warnings=payload.warnings||[];
        const scene=loader._createGeometry(payload.data);
        scene.userData.warnings=loader.warnings;
        return scene;
      }
      if(kind==='glb') return (await new GLTFLoader(manager).parseAsync(payload,'')).scene;
      const result=payload;
      const meshes=result.meshes.map(m=>{
        if(!m.attributes?.position?.array?.length||!m.index?.array?.length)throw Error('模型存在无法显示的零件，请补充 GLB 预览。');
        const geometry=new THREE.BufferGeometry();geometry.setAttribute('position',new THREE.Float32BufferAttribute(m.attributes.position.array,3));geometry.setIndex(m.index.array);
        if(m.attributes.normal?.array)geometry.setAttribute('normal',new THREE.Float32BufferAttribute(m.attributes.normal.array,3));else geometry.computeVertexNormals();
        const material=new THREE.MeshStandardMaterial({color:new THREE.Color(...(m.color||[0.65,0.74,0.88])),metalness:0.12,roughness:0.65,side:THREE.DoubleSide});
        const mesh=new THREE.Mesh(geometry,material);mesh.name=m.name||'';return mesh;
      });
      const build=node=>{const group=new THREE.Group();group.name=node.name||'';for(const index of node.meshes||[])group.add(meshes[index].clone());for(const child of node.children||[])group.add(build(child));return group;};
      return build(result.root);
    };
    object=await parse();
    const warnings=object.userData?.warnings||[];
    let geometryCount=0;object.traverse(n=>{if(n.geometry?.attributes?.position?.count)geometryCount++;});
    const bounds=new THREE.Box3().setFromObject(object);
    if(!geometryCount||bounds.isEmpty()||![...bounds.min.toArray(),...bounds.max.toArray()].every(Number.isFinite))throw Error(kind==='rhino-scene'?'此 3DM 缺少可显示的模型数据，请在 Rhino 中生成显示网格后保存，或补充 GLB 预览。':'此模型没有可预览的几何内容，请补充 GLB 预览。');
    message(warnings.length?'部分模型对象无法显示。请下载原文件核对，或补充完整 GLB 预览。':'拖动旋转 · 滚轮缩放 · 右键平移（手机可双指缩放）');
    const scene=new THREE.Scene();scene.background=new THREE.Color('#f1f4f9');
    const center=bounds.getCenter(new THREE.Vector3()),extent=bounds.getSize(new THREE.Vector3());
    const radius=Math.max(extent.x,extent.y,extent.z,0.01);
    object.position.sub(center);scene.add(object);scene.add(new THREE.HemisphereLight(0xffffff,0x68768d,2.5));
    const light=new THREE.DirectionalLight(0xffffff,3);light.position.set(radius,radius*2,radius*1.5);scene.add(light);
    const camera=new THREE.PerspectiveCamera(40,1,radius/10000,radius*100);camera.position.set(radius*1.4,radius, radius*1.7);
    renderer=new THREE.WebGLRenderer({antialias:true,alpha:false});renderer.setPixelRatio(Math.min(devicePixelRatio,2));host.append(renderer.domElement);
    renderer.domElement.setAttribute('aria-label','可旋转缩放的三维模型');
    controls=new OrbitControls(camera,renderer.domElement);controls.enableDamping=true;controls.minDistance=radius*.02;controls.maxDistance=radius*30;controls.saveState();
    const bar=document.createElement('div');bar.className='sf-model-controls';
    const help=document.createElement('span');help.textContent='旋转 / 缩放 / 平移';const reset=document.createElement('button');reset.className='sf-button sf-outline';reset.textContent='复位视角';reset.onclick=()=>controls.reset();bar.append(help,reset);host.append(bar);
    function fit(){const width=host.clientWidth,height=width<600?380:580;renderer.setSize(width,height);camera.aspect=width/height;camera.updateProjectionMatrix();}
    resize=new ResizeObserver(fit);resize.observe(host);fit();
    const render=()=>{if(disposed)return;controls.update();renderer.render(scene,camera);timer=requestAnimationFrame(render);};render();
    return cleanup;
  } catch(error){cleanup();throw error;}
}
