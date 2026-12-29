import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';

export async function mountInstrument(gl, initialAngle, signal, onLoss) {
  const canvas = gl.canvas;
  const response = await fetch('/static/assets/compass/instrument.glb', { signal });
  if (!response.ok) throw new Error('Compass asset unavailable');
  const { scene: model } = await new GLTFLoader().parseAsync(await response.arrayBuffer(), '');
  const disposeModel = () => {
    const materials = new Set();
    model.traverse(obj => {
      obj.geometry?.dispose();
      if (obj.material) [obj.material].flat().forEach(mat => materials.add(mat));
    });
    materials.forEach(mat => mat.dispose());
  };
  if (signal?.aborted) { disposeModel(); throw signal.reason; }
  const renderer = new THREE.WebGLRenderer({ canvas, context: gl, alpha: true, antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
  renderer.setClearColor(0, 0);
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  const scene = new THREE.Scene();
  const studio = new RoomEnvironment();
  const generator = new THREE.PMREMGenerator(renderer);
  const reflection = generator.fromScene(studio, .04);
  generator.dispose();
  studio.dispose();
  scene.environment = reflection.texture;
  scene.add(new THREE.HemisphereLight(0xffffff, 0x748878, 1.6), model);
  const key = new THREE.DirectionalLight(0xfff9eb, 2.8);
  key.position.set(-3,7,4);
  scene.add(key);
  const camera = new THREE.OrthographicCamera(-2.2,2.2,2,-2,.1,35);
  const needle = model.getObjectByName('Needle');
  let target = THREE.MathUtils.degToRad(initialAngle);
  needle.rotation.y = target;
  let frame = 0, visible = false, failed = false, last = 0;
  let pointerX = 0, pointerY = 0, scroll = 0;
  let tiltX = 0, tiltY = 0;
  const stage = canvas.parentElement;
  function draw(now) {
    frame = 0;
    if (!visible || failed) return;
    const fraction = 1 - Math.exp(-Math.min((now-last)/1000 || .016, .05)*9);
    last = now;
    const delta = Math.atan2(Math.sin(target-needle.rotation.y), Math.cos(target-needle.rotation.y));
    needle.rotation.y += delta*fraction;
    const dx = pointerX * .42 + scroll * .6 - tiltX;
    const dy = pointerY * .26 - tiltY;
    tiltX += dx*fraction;
    tiltY += dy*fraction;
    camera.position.set(3.7+tiltX,7.9+tiltY,4.5-tiltX*.4);
    camera.lookAt(0,0,-.2);
    renderer.render(scene,camera);
    if (Math.max(Math.abs(delta), Math.abs(dx), Math.abs(dy)) > .001) requestDraw();
  }
  function requestDraw() {
    if (visible && !frame && !failed) frame=requestAnimationFrame(draw);
  }
  function resize() {
    const {width,height}=stage.getBoundingClientRect();
    if (!width || !height) return;
    renderer.setSize(width,height,false);
    camera.top=2.2*height/width;
    camera.bottom=-camera.top;
    camera.updateProjectionMatrix();
    requestDraw();
  }
  function move(event) {
    const r=stage.getBoundingClientRect();
    pointerX=(event.clientX-r.left)/r.width*2-1;
    pointerY=(event.clientY-r.top)/r.height*2-1;
    requestDraw();
  }
  function reset() { pointerX=0; pointerY=0; requestDraw(); }
  function readScroll() {
    if (!visible) return;
    scroll=Math.min(1,window.scrollY/Math.max(1,stage.clientHeight));
    requestDraw();
  }
  function contextLost(event) {
    event.preventDefault();
    failed=true;
    cancelAnimationFrame(frame);
    onLoss();
  }
  const observer = new ResizeObserver(resize);
  observer.observe(stage);
  canvas.addEventListener('webglcontextlost',contextLost);
  stage.addEventListener('pointermove',move);
  stage.addEventListener('pointerleave',reset);
  window.addEventListener('scroll',readScroll,{passive:true});
  resize();
  return {
    bearing(deg) { target=THREE.MathUtils.degToRad(deg); requestDraw(); },
    visible(show) {
      visible=show;
      if (show) { readScroll(); requestDraw(); }
      else { cancelAnimationFrame(frame); frame=0; }
    },
    dispose() {
      visible=false;
      cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener('scroll',readScroll);
      stage.removeEventListener('pointermove',move);
      stage.removeEventListener('pointerleave',reset);
      canvas.removeEventListener('webglcontextlost',contextLost);
      disposeModel();
      reflection.dispose();
      renderer.dispose();
    },
  };
}
