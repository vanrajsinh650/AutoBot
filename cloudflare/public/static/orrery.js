// A miniature orthographic scene. Each object has a local XYZ basis.
// Draw the turned edges as ruled surfaces and paint the dial in its own XY plane.
const { sin, cos, PI } = Math;
const tau = 2 * PI;
const polar = (r, a) => [r * sin(a), -r * cos(a)];

function basis(roll, tilt, spin) {
  const c = cos(roll), s = sin(roll), u = cos(tilt), v = sin(tilt);
  const a = cos(spin), b = sin(spin);
  return {
    x: [c*a - s*u*b, s*a + c*u*b, v*b],
    y: [-c*b - s*u*a, -s*b + c*u*a, v*a],
    z: [s*v, -c*v, u]
  };
}

function plane(ctx, axis, height, draw) {
  const {x,y,z} = axis;
  ctx.save();
  ctx.transform(x[0],x[1],y[0],y[1],height*z[0],height*z[1]);
  draw();
  ctx.restore();
}

function stops(gradient, palette) {
  palette.forEach((value,i) => gradient.addColorStop(i/(palette.length-1), value));
  return gradient;
}
function line(ctx, x, y, dx, dy, ...colors) {
  return stops(ctx.createLinearGradient(x,y,dx,dy),colors);
}
function halo(ctx,x,y,r,color) {
  ctx.fillStyle = stops(ctx.createRadialGradient(x,y,0,x,y,r),[color,'transparent']);
  ctx.fillRect(x-r,y-r,2*r,2*r);
}
function circle(ctx, r, ink, width=0) {
  ctx.beginPath();
  ctx.arc(0,0,r,0,tau);
  if (width) {
    ctx.lineWidth = width;
    ctx.strokeStyle = ink;
    ctx.stroke();
  } else {
    ctx.fillStyle = ink;
    ctx.fill();
  }
}
function panel(ctx, points, fill) {
  ctx.beginPath();
  points.forEach(([x,y]) => ctx.lineTo(x,y));
  ctx.closePath();
  ctx.fillStyle = fill;
  ctx.fill();
}
function streak(ctx,x,y,r,alpha) {
  ctx.save();
  ctx.translate(x,y);
  ctx.globalAlpha *= alpha;
  halo(ctx,0,0,r,'#91ffcf99');
  ctx.rotate(.16);
  panel(ctx,[[0,-r], [.075*r,-.07*r],[r*.81,0],[.075*r,.07*r],[0,r],[-.075*r,.07*r],[-.81*r,0],[-.075*r,-.07*r]],'#f6fffb');
  ctx.restore();
}

const alloy = ['#50897a','#e9fffb','#56918a','#163733','#86b3a1','#fcfff0','#769a8c','#223531','#111c1c','#9dfdd2','#f8fff8','#5e8a82','#214238','#061915','#698b7e','#e9fffe','#50897a'];
const enamel = ['#087258','#152f27','#021911','#02684e','#15c782','#005341','#05281f','#041a16','#068867','#9afed1','#03735b','#0c4535','#031c16','#03644e','#087258'];

function dial(ctx, t, angle) {
  const silver = stops(ctx.createConicGradient(.12*sin(t*.55),0,0),alloy);
  const green = stops(ctx.createConicGradient(-.6+.24*sin(t*.72),0,0),enamel);
  circle(ctx,224,silver);
  circle(ctx,222,green);
  circle(ctx,216,'#91ffcd');
  circle(ctx,215,'#05221d');
  circle(ctx,211,silver);
  circle(ctx,204,'#00190f');
  circle(ctx,201,green);
  circle(ctx,198,stops(ctx.createRadialGradient(45,-62,15,0,0,199),
    ['#176452','#084a3a','#063127','#01251e','#021813','#003124']));
  circle(ctx,197,'#89ffca77',1.4);
  circle(ctx,167,'#64dfb184',.7);
  circle(ctx,137,'#63ffc24a',1);
  circle(ctx,99,'#74fcd637',.9);
  circle(ctx,62,'#76e0bb37',.9);
  ctx.save();
  for (let i=0; i<120; i++) {
    const major = i%10===0;
    ctx.fillStyle = i===0 ? '#bdff5b' : major ? '#ecfff8' : '#b7ffe1a8';
    ctx.fillRect(major?-1.55:-.7,-192,major?3.1:1.4,major?21:i%5===0?15:8);
    if (major) {
      ctx.fillStyle = '#a6ffd335';
      ctx.fillRect(-.5,-135,1,135);
    }
    ctx.rotate(tau/120);
  }
  ctx.textAlign='center';
  ctx.textBaseline='middle';
  for(let i=0;i<12;i++){
    const cardinal = i%3===0;
    ctx.font = cardinal ? 'bold 25px Arial,sans-serif':'13px monospace';
    ctx.fillStyle = i===0 ? '#c4ff67' : cardinal ? '#eafff1' : '#b6eada';
    ctx.fillText(cardinal ? 'NESW'[i/3] : String(i*30),0,-151);
    ctx.rotate(tau/12);
  }
  for(let i=0;i<8;i++) {
    const tip = [0,i%2 ? -88 : -128];
    panel(ctx,[tip,[-16,-15],[0,0]],i%2 ? '#248569' : '#69b89d');
    panel(ctx,[tip,[16,-15],[0,0]],i%2 ? '#135740' : '#236650');
    ctx.rotate(tau/8);
  }
  ctx.restore();

  // Revolving sweep beneath the glass, independent of the floating needle.
  const scan = t*.65;
  ctx.fillStyle = stops(ctx.createConicGradient(scan,0,0),['#69ffb957','#69ffb909','#69ffb900']);
  ctx.beginPath();
  ctx.arc(0,0,136,scan,scan+1.65);
  ctx.lineTo(0,0);
  ctx.fill();
  ctx.save();
  ctx.rotate(angle);
  ctx.translate(1,10);
  panel(ctx,[[0,-151],[33,0],[0,152],[-33,0]],'#00130fc2');
  ctx.restore();

  ctx.save();
  ctx.rotate(angle);
  for(const north of [true,false]) {
    const tip = [0,-159];
    panel(ctx,[tip,[-32,0],[0,12]],north ?
      line(ctx,0,-151,-30,0,'#f6ffc7','#d5ff69','#8afa44'):
      line(ctx,0,-151,0,0,'#ffffff','#bdede4','#5f918b'));
    panel(ctx,[tip,[31,0],[0,12]],north ?
      line(ctx,0,-153,28,0,'#cdff70','#47ed66','#00a155'):
      line(ctx,0,-151,25,0,'#effffa','#94b9b7','#325e56'));
    panel(ctx,[tip,[2,0],[-1,0]],'#ffffffbb');
    ctx.rotate(PI);
  }
  ctx.restore();

  circle(ctx,27,'#011e17');
  circle(ctx,24,silver);
  circle(ctx,19,'#082e27');
  circle(ctx,15,green);
  circle(ctx,9,'#d8ffe5');
  circle(ctx,7,'#9bff76');
  ctx.save();
  circle(ctx,198,'#0000');
  ctx.clip();
  const slide = 75*sin(t*.65);
  ctx.fillStyle = line(ctx,-140+slide,-188,65+slide,145,'#edfffe92','#c1ffe929','#ffffff00','#ffffff00','#79ffd518');
  ctx.fillRect(-200,-200,400,400);
  ctx.beginPath();
  ctx.arc(0,0,193,-PI,0);
  ctx.bezierCurveTo(64,-142,-48,57,-193,-2);
  ctx.fillStyle=line(ctx,0,-190,20,12,'#cbffee44','#85ecfd05','#b3ffe51f');
  ctx.fill();
  ctx.restore();
  streak(ctx,...polar(212,-.61+sin(t*.55)*.22),28,.7+.28*sin(t*2));
  streak(ctx,...polar(224,1.72+cos(t*.7)*.26),17,.73);
}

function instrument(ctx,axis,t,angle) {
  // The lower half of each turned cylinder is visible to the camera.
  const {x,y,z} = axis;
  const front = Math.atan2(y[2],x[2]);
  const point = (a,h) => [224*(x[0]*cos(a)+y[0]*sin(a))+h*z[0],224*(x[1]*cos(a)+y[1]*sin(a))+h*z[1]];
  const left=point(front-PI/2,0),right=point(front+PI/2,0);
  const metal = line(ctx,...left,...right,'#ccffee','#0a5648','#041614','#286c5f','#a2d3bc','#235e55','#072721','#021b13','#075a44','#39b685','#053a30');
  plane(ctx,axis,0,()=>{
    ctx.save();
    ctx.translate(0,-268);
    const steel = stops(ctx.createConicGradient(.18*sin(t),0,0),alloy);
    circle(ctx,42,'#03201d',18);
    circle(ctx,42,steel,14);
    circle(ctx,38,'#adfadf88',2);
    ctx.fillStyle = line(ctx,-22,0,22,0,...alloy);
    ctx.beginPath(); ctx.roundRect(-22,27,44,28,6); ctx.fill();
    ctx.restore();
  });
  plane(ctx,axis,-49,()=>circle(ctx,221,metal));
  for (const [start,end,paint] of [[-46,-39,metal],[-39,-35,'#61ffb9'],[-35,10,metal],[10,14,'#001914'],[14,18,'#a1eacf']]) {
    plane(ctx,axis,start,()=>circle(ctx,224,paint));
    panel(ctx,[point(front-PI/2,start),point(front+PI/2,start),point(front+PI/2,end),point(front-PI/2,end)],paint);
  }
  ctx.beginPath();
  for(let i=0;i<116;i++) {
    const a = front-PI/2+i*PI/116;
    ctx.moveTo(...point(a,-30)); ctx.lineTo(...point(a,7));
  }
  ctx.strokeStyle='#00181299';
  ctx.lineWidth=2.9;
  ctx.stroke();
  plane(ctx,axis,18,()=>dial(ctx,t,angle));
}

const glyphs = [
  'M-19 0a17 17 0 1 0 34 0a17 17 0 1 0 -34 0 M10 12L22 24',
  'M-19 0l13 14 26-29',
  'M-16 -22h21l12 12v32h-33Z M4 -21v13h12 M-8 2h16 M-8 11h10'
];

function token(ctx,index,active,t,size) {
  const axis = basis([-.26,.3,.22][index] + .18*sin(t),.52+.18*sin(t*.78),.12*cos(t*.9));
  ctx.save();
  ctx.scale(size,size);
  const radius=45;
  const edge = line(ctx,-45,3,45,3,'#d8ffe9','#1dbb77','#025437','#073327','#70fec0');
  const light = active ? '#baff75' : '#caffe4';
  for(const h of [-17,-9,-3,0,5]) {
    plane(ctx,axis,h,()=>{
      ctx.beginPath();
      ctx.roundRect(-radius,-radius,90,90,25);
      ctx.fillStyle = h===5
        ? line(ctx,-40,-55,40,55,...(active ? ['#e3ffba','#a8ff67','#18c572'] : ['#7df9bc','#188968','#064431','#0fc47a']))
        : edge;
      ctx.fill();
      if(h===5) {
        ctx.save();
        ctx.clip();
        const glint = 100*sin(t*.73);
        ctx.fillStyle=line(ctx,glint-62,0,glint+20,38,'#ffffff00','#ffffff59','#ffffff00');
        ctx.fillRect(-45,-45,90,90);
        ctx.restore();
        ctx.strokeStyle=light;
        ctx.lineWidth=2;
        ctx.stroke();
        ctx.lineJoin='round';
        ctx.lineCap='round';
        ctx.lineWidth=index===2?4.4:6.5;
        ctx.strokeStyle=active?'#004833':'#eafff5';
        if(!index) ctx.translate(-2,-3);
        ctx.stroke(new Path2D(glyphs[index]));
      }
    });
  }
  ctx.restore();
}

function orbit(ctx,t,radius,slope,front) {
  ctx.save();
  ctx.rotate(slope);
  const ellipse = a => [radius*cos(a),radius*.345*sin(a)];
  const start=front?0:PI;
  ctx.beginPath();
  ctx.ellipse(0,0,radius,radius*.345,0,start,start+PI);
  ctx.strokeStyle=line(ctx,-radius,0,radius,0,'#78ffad99','#9effde33','#6affbca8');
  ctx.lineWidth=1;
  ctx.stroke();
  const a = (t*.5+radius)%tau;
  if((sin(a)>0)===front) {
    for(let i=0;i<40;i++){
      const k=a-i*.016;
      ctx.beginPath();
      ctx.moveTo(...ellipse(k));
      ctx.lineTo(...ellipse(k-.02));
      ctx.strokeStyle='rgba(139,255,189,'+(1-i/40)+')';
      ctx.lineWidth=2.6-i*.05;
      ctx.stroke();
    }
    streak(ctx,...ellipse(a),15,1);
  }
  ctx.restore();
}

function pearl(ctx,x,y,r) {
  ctx.save();
  ctx.translate(x,y);
  circle(ctx,r,stops(ctx.createRadialGradient(-r*.38,-r*.45,r*.05,0,0,r),['#ffffff','#aeffca','#27ce84','#047061','#003f34','#0fbe87']));
  ctx.restore();
}

// Back-project a floating tool onto the tilted dial, relative to the pivot.
// Tracking in dial coordinates keeps the tip aligned during parallax and scroll.
function trackTool(needle,axis,tool,stage,t,dt,still) {
  const {x,y,z}=axis;
  const dx=tool.x-18*z[0], dy=tool.y-18*z[1];
  const target=Math.atan2(dx*y[1]-dy*y[0], dx*x[1]-dy*x[0]);
  if(needle.stage!==stage) {
    needle.stage=stage;
    needle.since=t;
  }
  if(still || needle.angle===null) {
    needle.angle=target;
    needle.velocity=0;
    return;
  }
  const delta=target-needle.angle;
  const turn=Math.atan2(sin(delta),cos(delta));
  needle.velocity=(needle.velocity+turn*64*dt)*Math.exp(-7*dt);
  needle.angle+=needle.velocity*dt;
}

const locations=[[226,-187],[-275,-88],[203,194]];

export function renderCompass(ctx,t,stage,needle,px,py,scroll,hover,dt,still) {
  ctx.save();
  ctx.translate(380+px*13,330+py*9+11*sin(t*1.04));
  ctx.rotate(-.48*scroll);
  const zoom=1-.09*scroll;
  ctx.scale(zoom,zoom);
  halo(ctx,5,70,291,'#000f0c94');
  const angles = [-.38+.095*sin(t*.5),.44+.13*cos(t*.48)];
  const tracks = [354,321];
  const orbits = front => tracks.forEach((radius,i)=>orbit(ctx,t+i*5,radius,angles[i],front));
  orbits(false);
  pearl(ctx,290+sin(t)*10,-160+cos(t)*15,13);
  pearl(ctx,-192+cos(t*.9)*18,225+sin(t)*27,8);
  const tools=locations.map(([x,y],i)=>{
    const clock=t*.88+i*2;
    const spread=1-scroll*.29;
    return {x:x*spread+22*sin(clock)+px*8,y:y*spread+25*cos(clock)+py*12,clock};
  });
  const axis=basis(.52+.2*px+.03*cos(t*.7),.69+.12*sin(t*.74)+.16*py+.44*scroll,-.85+.15*sin(t*.5));
  trackTool(needle,axis,tools[stage],stage,t,dt,still);
  instrument(ctx,axis,t,needle.angle);
  orbits(true);
  const targets=tools.map(({x,y,clock},i)=>{
    ctx.save();
    ctx.translate(x,y);
    const {e,f}=ctx.getTransform();
    if(stage===i || hover===i) halo(ctx,0,0,102,'#76ff994f');
    // A soft impact as the spring reaches its new bearing.
    if(stage===i && !still) {
      const age=Math.max(0,t-needle.since-.23);
      const bounce=.25*sin(age*14)*Math.exp(-age*4);
      ctx.scale(1+bounce,1-bounce*.58);
      if(age<1) circle(ctx,48+50*age,'rgba(188,255,150,'+.62*sin(PI*age)**2+')',1.6);
    }
    token(ctx,i,stage===i,clock,[.99,.96,1.05][i]*(hover===i ? 1.12 : 1));
    ctx.restore();
    return {x:e/ctx.canvas.width, y:f/ctx.canvas.height};
  });
  pearl(ctx,-287+30*cos(t*.68),155+28*sin(t*.9),16);
  pearl(ctx,310+6*cos(t),47+33*sin(t),7);
  ctx.restore();
  return targets;
}
