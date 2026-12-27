import {fly} from './flight.js';

const root = document.querySelector('#studio-world');
const stops = [...root.querySelectorAll('button[data-scene]')];
const steps = [
  {
    view:'discovery', name:'Discover', caption:'Find roles worth exploring.',
    title:'Start with a role.', copy:'Search for a job title or import a posting. Open a role to see the employer’s requirements.',
    sample:'<b>Product designer</b><span>Remote · Full time</span><span>Figma · Prototyping</span>'
  },
  {
    view:'matching', name:'Evaluate', caption:'See where your skills fit.',
    title:'Check the evidence.', copy:'Compare the role with your resume. Look for required skills, gaps, and eligibility issues before you invest time.',
    sample:'<b>Role fit</b><span>✓ Figma on resume</span><span>+ Add prototype example</span>'
  },
  {
    view:'packs', name:'Prepare', caption:'An application with your name on it.',
    title:'Make the draft yours.', copy:'Prepare a draft, review each answer, and fill in any missing details. You submit on the employer’s site.',
    sample:'<b>Application draft</b><span>✓ Resume reviewed</span><span>Cover letter · Editing…</span>'
  }
];
let mode = 0;
function selectStep(i) {
  mode = i;
  root.dataset.scene = i;
  stops.forEach((stop,index) => stop.setAttribute('aria-pressed',String(i===index)));
  document.querySelector('#world-stage-title').textContent = '0'+(i+1)+'  /  '+steps[i].name;
  document.querySelector('#world-caption').textContent = steps[i].caption;
}
const flight = fly(root,()=>selectStep((mode+1)%steps.length));
selectStep(0);
stops.forEach((stop,i) => stop.onclick = () => {
  selectStep(i);
  flight.restart();
});
const visit = view => document.querySelector('#nav-'+view).click();
document.querySelector('.step-link').onclick = () => visit(steps[mode].view);
document.querySelector('#home-link').onclick = () => visit('mission');
document.querySelector('#studio-profile').onclick = () => visit('profile');
for (const id of ['gps-discover','matching-start-discovery','packs-start-discovery']) {
  document.getElementById(id).onclick = () => visit('discovery');
}

const tour = document.querySelector('#walkthrough');
const back = tour.querySelector('#previous-step');
const next = tour.querySelector('#next-step');
let chapter = 0;
const instrument = tour.querySelector('.instrument');
const bearings = [16, -61, -153];
const reduce = matchMedia('(prefers-reduced-motion: reduce)');
let compass, loading = false;
async function updateCompass() {
  const animated = tour.open && !reduce.matches && !document.hidden;
  instrument.querySelector('img').src = '/static/assets/compass/bearing-'+chapter+'.webp';
  if (!compass && animated && !loading && !navigator.connection?.saveData) {
    loading = true;
    try {
      const gl = instrument.querySelector('canvas').getContext('webgl2', {
        alpha:true, antialias:true, powerPreference:'low-power', failIfMajorPerformanceCaveat:true
      });
      if (!gl) return;
      const {mountInstrument} = await import('./compass-scene.js');
      compass = await mountInstrument(gl, bearings[chapter], undefined, () => {
        instrument.classList.remove('ready');
        compass?.dispose();
        compass = null;
      });
      return updateCompass();
    } catch (error) {
      console.warn("Compass using static bearings", error);
      // Each bearing has a matching poster for browsers without hardware WebGL.
      return;
    }
  }
  instrument.classList.toggle('ready', Boolean(compass && animated));
  compass?.visible(animated);
  compass?.bearing(bearings[chapter]);
}
tour.addEventListener('close', updateCompass);
reduce.addEventListener('change',updateCompass);
document.addEventListener('visibilitychange',updateCompass);
function showStep(i) {
  chapter = i;
  const step = steps[i];
  tour.querySelector('#tour-count').textContent = 'Example · 0'+(i+1)+' / 03 · '+step.name;
  tour.querySelector('#tour-title').textContent = step.title;
  tour.querySelector('#tour-copy').textContent = step.copy;
  tour.querySelector('.demo-paper').innerHTML = step.sample;
  back.disabled = i===0;
  next.textContent = i===2 ? 'Discover jobs →' : 'Next step →';
  if (!tour.open) tour.showModal();
  updateCompass();
}
document.querySelector('.tour-trigger').onclick = () => showStep(0);
tour.querySelector('.dismiss').onclick = () => tour.close();
back.onclick = () => showStep(chapter-1);
next.onclick = () => {
  if (chapter<2) showStep(chapter+1);
  else { tour.close(); visit('discovery'); }
};
tour.onclick = event => {
  if(event.target===tour && !tour.matches(':hover')) tour.close();
};
const introductions = {
  discovery:['01 / DISCOVER','Find roles that fit.','Search sources, inspect opportunities, and choose what deserves your time.'],
  matching:['02 / EVALUATE','See the match clearly.','Review role fit and the evidence behind it before you prepare.'],
  packs:['03 / PREPARE','Prepare with purpose.','Shape the materials in your voice and review each draft.'],
  'apply-portals':['YOUR SHORTLIST','Your opportunities, together.','Review the roles and application links you have collected.'],
  applications:['YOUR PROGRESS','Know where you stand.','Track prepared and confirmed applications in one place.'],
  profile:['YOUR FOUNDATION','Start with your experience.','Give AutoBot the context to find and assess relevant roles.'],
  settings:['YOUR WORKSPACE','Set your direction.','Tune discovery, review, and application preferences.'],
};
for(const [view,copy] of Object.entries(introductions)) {
  const heading=document.createElement('header');heading.className='workspace-intro';
  const label=document.createElement('span');label.textContent=copy[0];
  const title=document.createElement('h2');title.textContent=copy[1];
  const subtitle=document.createElement('p');subtitle.textContent=copy[2];
  const mascot=document.createElement('img');
  mascot.className='intro-mascot';
  mascot.src='/static/assets/mascot/mascot-compass.webp';
  mascot.alt='';
  mascot.width=445;mascot.height=427;
  heading.append(label,title,subtitle,mascot);document.querySelector('#view-'+view).prepend(heading);
}
