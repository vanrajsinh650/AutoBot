import { renderCompass } from './orrery.js';

// Seeded positions keep the stars in place across resizes and preference changes.
const stars = Array.from({length:115},(_,i) => [
  (i*.61803)%1, (i*i*.03187)%1, .55+(i%4)*.23
]);

function currents(ctx,w,h,time,scroll) {
  ctx.clearRect(0,0,w,h);
  for(const [x,y,r] of stars) {
    ctx.beginPath();
    ctx.arc(w*x+8*Math.sin(time*.2+y*7),y*h+Math.cos(time*.34+x*22)*10,r,0,7);
    ctx.fillStyle = 'rgba(175,255,213,'+(.33+.27*Math.sin(time*1.55+x*66))+')';
    ctx.fill();
  }
  const light = ctx.createLinearGradient(0,0,w,0);
  light.addColorStop(0,'#22bb79');
  light.addColorStop(.4,'#01b579');
  light.addColorStop(.75,'#84ff96');
  light.addColorStop(1,'#09d89e');
  ctx.strokeStyle = light;
  const phase=time*.63;
  for(let i=0;i<56;i++) {
    const k=i/55, wave=Math.sin(phase+k*2.2);
    ctx.globalAlpha = .06+.20*Math.pow(Math.sin(k*4+phase),6);
    ctx.beginPath();
    ctx.moveTo(-5,h*(.66+.16*k+.12*wave));
    ctx.bezierCurveTo(w*.26,h*(1.15-.32*k),w*.46,h*(1.04+.14*wave-scroll*.36),w*.66,h*(.55+.13*k));
    ctx.bezierCurveTo(w*.77,h*(.32+.34*k),w*.88,h*(.54-.58*k+.14*wave),w+5,h*(.33-.25*k+.12*wave));
    ctx.stroke();
  }
  ctx.globalAlpha=1;
}

function surface(canvas,limit) {
  const ctx=canvas.getContext('2d');
  const ratio=Math.min(window.devicePixelRatio || 1,limit);
  const width=canvas.clientWidth, height=canvas.clientHeight;
  canvas.width=Math.round(width*ratio);
  canvas.height=Math.round(height*ratio);
  ctx?.setTransform(ratio,0,0,ratio,0,0);
  return {ctx,width,height};
}

export function fly(root,onStep) {
  const reduced=matchMedia('(prefers-reduced-motion: reduce)');
  // Use the change event as the sole trigger for switching the render loop.
  let still=reduced.matches;
  const events=new AbortController();
  const opts={signal:events.signal};
  const canvas=root.querySelector('.flight');
  const sky=root.querySelector('.currents');
  const scroller=root.closest('.view-scroll') || window;
  const baseline=scroller===window ? 72 : 0;
  const clamp=x=>Math.max(-1,Math.min(1,x));
  let visible=true, frame, interval, previous, clock=0;
  let scene, field;
  const needle={angle:null, velocity:0, stage:0, since:0};
  let px=0, py=0, aimX=0, aimY=0, scroll=0;
  const stops=[...root.querySelectorAll('.stops button')];
  let targets=[], hover=-1;
  function hit(event) {
    const rect=canvas.getBoundingClientRect();
    return targets.findIndex(point=>Math.hypot(
      rect.left+point.x*rect.width-event.clientX,
      rect.top+point.y*rect.height-event.clientY
    ) < rect.width*.071);
  }

  function readScroll() {
    if(!visible && !still) return;
    const top=scroller===window ? baseline : scroller.getBoundingClientRect().top;
    const box=root.getBoundingClientRect();
    scroll=still || !box.height ? 0 : Math.max(0,clamp((top-box.top)/box.height));
    root.style.setProperty('--travel',scroll);
  }
  function draw(dt) {
    if(!scene?.width || !scene.ctx) return;
    const {ctx,width,height}=scene;
    const step=Math.max(0,stops.findIndex(button=>button.getAttribute('aria-pressed')==='true'));
    const approach=1-Math.exp(-dt*6);
    px+=(aimX-px)*approach;
    py+=(aimY-py)*approach;
    if(field.ctx) currents(field.ctx,field.width,field.height,clock,scroll);
    ctx.clearRect(0,0,width,height);
    ctx.save();
    ctx.scale(width/760,height/660);
    targets=renderCompass(ctx,clock,step,needle,px,py,scroll,still ? -1 : hover,dt,still);
    ctx.restore();
    root.classList.add('has-instrument');
  }
  function animate(now) {
    const elapsed=now-previous;
    if(elapsed>=1000/45) {
      const dt=Math.min(.065,elapsed/1000);
      previous=now;
      clock+=dt;
      draw(dt);
    }
    frame=requestAnimationFrame(animate);
  }
  function restart() {
    cancelAnimationFrame(frame);
    clearInterval(interval);
    if(still) px=py=aimX=aimY=clock=0;
    readScroll();
    if(!visible || document.hidden) return;
    if(still) {
      draw(0);
      return;
    }
    previous=performance.now();
    frame=requestAnimationFrame(animate);
    interval=setInterval(()=>{
      if(!root.querySelector('.step-link:hover, .basecamp :focus-visible')) onStep();
    },6500);
  }
  function size() {
    scene=surface(canvas,2);
    field=surface(sky,1);
    readScroll();
    draw(0);
  }
  const resize=new ResizeObserver(size);
  resize.observe(canvas);
  resize.observe(root);
  const observer=new IntersectionObserver(([entry])=>{
    if(entry.isIntersecting===visible) return;
    visible=entry.isIntersecting;
    restart();
  });
  observer.observe(root);
  // The animated tokens are pointer shortcuts for the fixed keyboard controls.
  canvas.addEventListener('click',e=>stops[hit(e)]?.click(),opts);
  canvas.addEventListener('pointermove',e=>{
    hover=hit(e);
    canvas.style.cursor=hover<0?'':'pointer';
  },opts);
  canvas.addEventListener('pointerleave',()=>{hover=-1;},opts);
  root.addEventListener('pointermove',e=>{
    if(still || e.pointerType==='touch') return;
    const box=canvas.getBoundingClientRect();
    aimX=clamp(2*(e.clientX-box.left)/box.width-1);
    aimY=clamp(2*(e.clientY-box.top)/box.height-1);
  },opts);
  root.addEventListener('pointerleave',()=>{ aimX=aimY=0; },opts);
  const selected=new MutationObserver(()=>{ if(still) draw(0); });
  selected.observe(root.querySelector('.stops'),{subtree:true,attributeFilter:['aria-pressed']});
  scroller.addEventListener('scroll',readScroll,{...opts,passive:true});
  reduced.addEventListener('change',event=>{
    still=event.matches;
    restart();
  },opts);
  document.addEventListener('visibilitychange',restart,opts);
  size();
  restart();
  return {
    restart,
    dispose() {
      events.abort();
      observer.disconnect();
      selected.disconnect();
      resize.disconnect();
      clearInterval(interval);
      cancelAnimationFrame(frame);
    }
  };
}
