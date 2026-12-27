# Career in motion

[![Watch the 20-second tour of the AutoBot compass](dashboard.webp)](motion.mp4)

[Motion preview](motion.mp4) · [Dashboard](dashboard.webp) · [Phone](phone.webp) · [Walkthrough](guide.webp) · [Public site](landing.webp) · [Report compass](compass.webp) · [Folding map](map.webp)

The private AutoBot workspace in `src/web/static` and the separate Next.js public site in `career-gps-redesign` share one visual direction. The public career check keeps its existing destination, configurable with `NEXT_PUBLIC_APP_URL`. The dashboard continues to require manual review and submission.

## Motion direction

The compass floats above a moving field of light. The needle follows the highlighted tool as the dial tilts. A small pulse marks each new step. Click a tool or use the numbered buttons, then follow the link beside the steps to open that part of the product. Pointer movement changes the viewing angle, and scrolling tilts the compass and draws the tools closer.

The steps advance every 6.5 seconds. Keyboard focus in the step bar holds the current selection, as does hovering over its destination link. With system reduced motion enabled, the dial stays still and responds to manual step changes.

The hero uses code to project the three-dimensional compass and tools onto a canvas. A second canvas draws the stars and light currents. A static compass serves as a fallback before initialization. The walkthrough and public report continue to use their interactive Three.js model. The public closing map folds in CSS, with a moving route drawn in SVG.

## Reference notes

- [Kestrel on Awwwards](https://www.awwwards.com/sites/kestrel) and the [design team's case study](https://fuselabcreative.com/our-projects/kestrel/) show how a globe can guide a decision. Here the needle points to the next career action. The [Webflow tablet demo](https://webflow.com/made-in-webflow/website/3d-tablet-scroll-animation-in-webflow-or-free-template) informed the scroll-linked tilt.
- [MotionSites on Curated](https://curated.design/sites/s/167388/) informed the dark canvas, tightly set headlines and compact controls. [Hirewise](https://www.motionsites.ai/design/job-dashboard) shows how an expressive green scene can share space with a job-search interface.
- [Premotio](https://motionsites.org/prompts/premotio-flying-card-vortex-landing-page) inspired the changes in object depth as the page scrolls. [Design World](https://motionsites.org/prompts/design-world) inspired the reflective glass and inertial movement.
- [Plnty](https://curated.design/sites/s/261267/) and [Subframe](https://curated.design/sites/s/190825/) informed the continuous motion around readable typography. [Sphere](https://curated.design/sites/s/281836/) informed the bright active markers and fine orbital lines.

These adaptations use public prompt excerpts and visible examples. Some full prompts required a subscription or account.

## Local review

With AutoBot’s environment active, run `python main.py --ui --port 8000`. For the public site, run `npm run build` and `npm run start` inside `career-gps-redesign`. The previews use an isolated test database. The MP4 samples the dashboard at 25 frames per second with scripted pointer movement.

The two repositories can ship independently. Keep the corresponding copies of `summit.css`, `flight.js` and `orrery.js` in sync when changing the shared scene.
