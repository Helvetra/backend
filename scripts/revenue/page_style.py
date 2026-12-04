"""
Styling and hover behaviour for the revenue page.
Colours are defined once per theme so light and dark mode stay in step.
"""

_DARK = """
  color-scheme: dark;
  --surface: #191919; --panel: #232323; --line: #383838;
  --text: #efefef; --muted: #9c9c9c;
  --series-1: #338ced; --series-2: #e76624;
"""

STYLE = (
    """
.viz-root {
  color-scheme: light;
  --surface: #ffffff; --panel: #f6f6f6; --line: #e3e3e3;
  --text: #191919; --muted: #666666;
  --series-1: #257de0; --series-2: #f47230;
}
@media (prefers-color-scheme: dark) { .viz-root {"""
    + _DARK
    + """} html { background: #191919; } }
html { background: #ffffff; }
body { margin: 0; font: 15px/1.5 -apple-system, "Helvetica Neue", Arial, sans-serif; }
.viz-root { background: var(--surface); color: var(--text); max-width: 860px;
  margin: 0 auto; padding: 32px 20px 64px; }
h1 { font-size: 24px; margin: 0; }
h2 { font-size: 16px; margin: 0 0 2px; }
header { margin-bottom: 24px; }
section { margin-top: 40px; }
.sub { color: var(--muted); margin: 0 0 12px; font-size: 13px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
.tile { background: var(--panel); border-radius: 10px; padding: 14px 16px; }
.tile-label, .tile-detail { color: var(--muted); font-size: 13px; }
.tile-value { font-size: 26px; font-weight: 600; font-variant-numeric: tabular-nums; }
.legend { display: flex; gap: 16px; font-size: 13px; margin-bottom: 4px; }
.key { display: inline-flex; align-items: center; gap: 6px; }
.swatch { width: 10px; height: 10px; border-radius: 2px; display: inline-block; }
.s1 { fill: var(--series-1); background: var(--series-1); }
.s2 { fill: var(--series-2); background: var(--series-2); }
.chart { width: 100%; height: auto; display: block; }
.grid { stroke: var(--line); stroke-width: 1; }
.axis { fill: var(--muted); font-size: 11px; }
.value { fill: var(--text); font-size: 11px; font-weight: 600; }
.hit { fill: transparent; }
.hit:hover { fill: var(--text); fill-opacity: 0.05; }
table { border-collapse: collapse; width: 100%; font-size: 14px;
  font-variant-numeric: tabular-nums; }
th, td { text-align: left; padding: 7px 10px 7px 0; border-bottom: 1px solid var(--line); }
th { color: var(--muted); font-weight: 500; font-size: 13px; }
.num { text-align: right; padding-right: 0; }
details { margin-top: 8px; font-size: 13px; }
summary { color: var(--muted); cursor: pointer; }
.notes { color: var(--muted); font-size: 13px; padding-left: 18px; }
#tip { position: fixed; pointer-events: none; background: #191919; color: #efefef;
  padding: 8px 10px; border-radius: 6px; font-size: 12px; line-height: 1.5; white-space: pre;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.25); }
"""
)

SCRIPT = """
const tip = document.getElementById('tip');
document.querySelectorAll('.hit').forEach((hit) => {
  hit.addEventListener('mousemove', (event) => {
    tip.textContent = hit.dataset.tip.split('|').join('\\n');
    tip.hidden = false;
    const flip = event.clientX > window.innerWidth - 220;
    tip.style.left = (flip ? event.clientX - tip.offsetWidth - 14 : event.clientX + 14) + 'px';
    tip.style.top = (event.clientY + 14) + 'px';
  });
  hit.addEventListener('mouseleave', () => { tip.hidden = true; });
});
"""
