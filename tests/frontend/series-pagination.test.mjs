import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSeriesBrowse } from '../../web/js/features/discovery/series-browse.js';
import { createCatalogSeed } from '../../web/js/features/discovery/catalog-seed.js';
import { createInfiniteScroll } from '../../web/js/shared/components/infinite-scroll.js';
import { readFileSync } from 'node:fs';

function fixture(responses, waitForRetry = async () => {}) {
  const nodes = new Map();
  const node = () => Object.assign(new EventTarget(), { value: '', children: [], replaceChildren() { this.children=[]; }, appendChild(child) { this.children.push(child); } });
  const root = { ownerDocument: { createElement: node }, querySelector(id) { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); } };
  const state = { results: Array.from({length:32}, (_,i)=>({base_slug:`series-${i}`})), sources:[], browseMode:'discover', page:1, lastPageFull:true, browseRequestSeq:0, epPicked:new Set(), loadError:'' };
  const calls=[]; const applied=[]; const scheduled=[]; let rechecks=0; const noop=()=>{};
  const browse=createSeriesBrowse(root,{ seriesState:state, getActiveTab:()=> 'serien', waitForRetry,
    scheduleRecheck(callback) { scheduled.push(callback); },
    syncSearchClearButtons:noop,closeSearchSuggestions:noop,rememberSearch:noop,renderSeriesTiles:noop,
    updateSeriesInfiniteState:noop,showSeriesDetail:noop,firstEpisodeSlug:noop,updateSeriesStatus:noop,
    refreshSeriesJellyfinStatus:noop,recheckSeriesInfinite(){ rechecks += 1; },preloadSeriesPosterImages:noop,
    syncSeriesCatalogFromHome:noop,renderSeriesResults:noop,refreshSeriesCatalogInBackground:noop,
    applySeriesResults(data) { applied.push(data); state.results.push(...data.results); state.page=data.page; state.partialPageCount=data.partialPageCount || 0; state.lastPageFull=data.has_more; state.loadError=''; },
    client:{ async get(url,options) { calls.push({url,options}); const result=responses.shift(); if (result instanceof Error) throw result; return result; } },
  });
  browse.mount(); return {browse,state,calls,applied,scheduled,get rechecks(){ return rechecks; }};
}
const pending=()=>Object.assign(new Error('Dieser Serienabschnitt wird vorbereitet'),{status:409,code:'series_catalog_pending'});
const page2={page:2,has_more:false,results:[{base_slug:'series-32'}]};

test('visible series end recovers when browser observers and scroll events do not fire', async t => {
  const previousFrame = globalThis.requestAnimationFrame;
  const previousCancel = globalThis.cancelAnimationFrame;
  globalThis.requestAnimationFrame = callback => setTimeout(callback, 0);
  globalThis.cancelAnimationFrame = clearTimeout;
  t.after(() => {
    globalThis.requestAnimationFrame = previousFrame;
    globalThis.cancelAnimationFrame = previousCancel;
  });
  class SilentObserver { observe() {} disconnect() {} }
  const win = Object.assign(new EventTarget(), {
    innerHeight: 800, scrollY: 0, getComputedStyle: () => ({ overflowY: 'visible' }),
    IntersectionObserver: SilentObserver, ResizeObserver: SilentObserver,
  });
  const root = Object.assign(new EventTarget(), { scrollTop: 0, ownerDocument: { defaultView: win } });
  let top = 1100;
  const sentinel = { classList: { contains: () => false }, getBoundingClientRect: () => ({ top, bottom: top + 60 }) };
  const reveals = [];
  let resolve;
  const revealed = new Promise(done => { resolve = done; });
  const infinite = createInfiniteScroll(root, {
    sentinel, revealAtEnd: true, loadNext({ reveal }) { reveals.push(reveal); if (reveal) resolve(); },
  });
  infinite.mount();
  try {
    await new Promise(done => setTimeout(done, 20));
    assert.deepEqual(reveals, [false]);
    top = 850; // The footer may sit just beyond the viewport behind the dock.
    await Promise.race([
      revealed,
      new Promise((_, reject) => {
        const timer = setTimeout(() => reject(new Error('Visible end was never rechecked')), 3000);
        t.after(() => clearTimeout(timer));
      }),
    ]);
    assert.equal(reveals.at(-1), true);
  } finally { infinite.unmount(); }
});

test('only downward input reveals buffered pages, including wheel and touch at the bottom',t=>{
  const frames=new Map(); let frameId=0;
  const originalRequest=globalThis.requestAnimationFrame, originalCancel=globalThis.cancelAnimationFrame;
  globalThis.requestAnimationFrame=callback=>{frames.set(++frameId,callback);return frameId;};
  globalThis.cancelAnimationFrame=id=>frames.delete(id);
  t.after(()=>{
    if(originalRequest) globalThis.requestAnimationFrame=originalRequest; else delete globalThis.requestAnimationFrame;
    if(originalCancel) globalThis.cancelAnimationFrame=originalCancel; else delete globalThis.cancelAnimationFrame;
  });
  const win=Object.assign(new EventTarget(),{scrollY:0,innerHeight:800,getComputedStyle:()=>({overflowY:'visible'})});
  const root=Object.assign(new EventTarget(),{scrollTop:0,ownerDocument:{defaultView:win}});
  const sentinel={classList:{contains:()=>false},getBoundingClientRect:()=>({top:900})};
  const reveals=[];
  const infinite=createInfiniteScroll(root,{sentinel,trackScrollIntent:true,loadNext:({reveal})=>reveals.push(reveal)});
  const flush=()=>{const callbacks=[...frames.values()];frames.clear();callbacks.forEach(callback=>callback());};
  const fire=(name,values={})=>{win.dispatchEvent(Object.assign(new Event(name),values));flush();};
  infinite.mount();flush();
  fire('wheel',{deltaY:200});
  fire('resize');
  fire('wheel',{deltaY:-200});
  fire('touchstart',{touches:[{clientY:200}]});
  fire('touchmove',{touches:[{clientY:100}]});
  win.scrollY=100;fire('scroll');
  win.scrollY=0;fire('scroll');
  assert.deepEqual(reveals,[false,true,false,true,true,false]);
  infinite.unmount();
});

test('prefetched series remain invisible until a later downward scroll', async()=>{
  const h=fixture([page2]);
  try {
    await h.browse.next();
    assert.ok(!h.state.loadingBrowse);
    assert.equal(h.applied.length,0);
    assert.equal(h.state.results.length,32);
    assert.equal(h.state.page,1);
    await h.browse.next();
    assert.equal(h.applied.length,0);
    assert.equal(h.calls.length,1);
    await h.browse.next({reveal:true});
    assert.equal(h.applied.length,1);
    assert.equal(h.state.results.length,33);
    assert.equal(h.state.page,2);
  } finally { h.browse.unmount(); }
});

test('scrolling while a page is pending appends it on arrival without another gesture',async()=>{
  let release;
  const h=fixture([new Promise(resolve=>{release=resolve;})]);
  try {
    const loading=h.browse.next({reveal:true});
    assert.ok(!h.state.loadingBrowse);
    assert.equal(h.state.results.length,32);
    release(page2);
    await loading;
    assert.equal(h.applied.length,1);
    assert.equal(h.state.results.length,33);
  } finally {h.browse.unmount();}
});

test('downward demand survives transient warmup retries', async()=>{
  const h=fixture([pending(),pending(),pending(),page2]);
  try {
    await h.browse.next({reveal:true});
    assert.equal(h.state.results.length,32);
    h.scheduled.shift()();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(h.state.results.length,33);
    assert.equal(h.applied.length,1);
  } finally {h.browse.unmount();}
});

test('partial follow-up appears immediately and resumes the same page without another gesture', async () => {
  const partial = { ...page2, has_more: true, partial_page: true };
  const tail = { ...page2, results: [{ base_slug: 'series-33' }] };
  const h = fixture([partial, tail]);
  try {
    await h.browse.next({ reveal: true });
    assert.equal(h.state.results.length, 33);
    assert.equal(h.state.page, 1);
    assert.equal(h.state.waitingForNextPage, true);
    h.scheduled.shift()();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(h.calls.map(({ url }) => new URL(url, 'http://rd').searchParams.get('received')), ['0', '1']);
    assert.ok(h.calls.every(({ url }) => url.includes('page=2')));
    assert.equal(h.state.page, 2);
    assert.equal(h.state.partialPageCount, 0);
    assert.equal(h.state.waitingForNextPage, false);
    assert.equal(h.state.results.length, 34);
  } finally { h.browse.unmount(); }
});

test('switching catalogs discards a late prefetched response',async()=>{
  let release;
  const h=fixture([new Promise(resolve=>{release=resolve;}),{page:1,has_more:false,results:[{base_slug:'new-mode'}]}]);
  try {
    const loading=h.browse.next();
    await h.browse.browse('new',1);
    release(page2);
    await loading;
    await h.browse.next({reveal:true});
    assert.equal(h.applied.length,1);
    assert.equal(h.applied[0].results[0].base_slug,'new-mode');
  } finally {h.browse.unmount();}
});

test('a pending initial series page retries page one before advancing offsets',async()=>{
  const h=fixture([pending(),pending(),pending(),{...page2,page:1}]);
  try {
    await h.browse.browse('discover',1);
    assert.equal(h.applied.length,0);
    assert.equal(h.scheduled.length,1);
    h.scheduled.shift()();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(h.calls.length,4);
    assert.ok(h.calls.every(call=>call.url.includes('page=1')));
    assert.equal(h.applied.length,1);
  } finally { h.browse.unmount(); }
});

test('series pagination retries preparing page without skipping or losing the first 32 cards',async()=>{
  const h=fixture([pending(),page2]);
  try { await h.browse.next(); assert.equal(h.applied.length,0); await h.browse.next({reveal:true}); assert.equal(h.calls.length,2); assert.ok(h.calls.every(call=>call.url.includes('page=2'))); assert.equal(h.state.results.length,33); assert.equal(h.state.page,2); assert.equal(h.state.loadError,''); } finally {h.browse.unmount();}
});

test('transient series warmup never permanently disables infinite scrolling',async()=>{
  const h=fixture([pending(),pending(),pending(),page2]);
  try {
    await h.browse.next();
    assert.equal(h.calls.length,3);
    assert.equal(h.state.page,1);
    assert.equal(h.state.results.length,32);
    assert.equal(h.state.loadError,'');
    assert.equal(h.scheduled.length,1);
    h.scheduled.shift()();
    await h.browse.next();
    assert.equal(h.calls.length,4);
    assert.equal(h.state.page,1);
    await h.browse.next({reveal:true});
    assert.equal(h.state.page,2);
    assert.equal(h.state.results.length,33);
  } finally {h.browse.unmount();}
});

test('leaving series during retry backoff prevents another request',async()=>{
  let resume,started; const waiting=new Promise(resolve=>{started=resolve;});
  const h=fixture([pending(),page2],async()=>{started(); await new Promise(resolve=>{resume=resolve;});});
  const load=h.browse.next(); await waiting;
  h.browse.unmount(); resume?.(); await load;
  assert.equal(h.calls.length,1); assert.equal(h.applied.length,0); assert.equal(h.calls[0].options.signal.aborted,true);
});

for (const failure of [Object.assign(new Error('Offline'), {code:'network_error'}), Object.assign(new Error('Unavailable'), {status:503})]) {
  test(`series pagination recovers from ${failure.code || failure.status}`, async()=>{
    const h=fixture([failure,page2]);
    try { await h.browse.next(); await h.browse.next({reveal:true}); assert.equal(h.calls.length,2); assert.equal(h.state.page,2); } finally {h.browse.unmount();}
  });
}

test('permanent request errors are not retried',async()=>{
  const h=fixture([Object.assign(new Error('Invalid request'),{status:400})]);
  try { await h.browse.next(); assert.equal(h.state.loadError,''); await h.browse.next({reveal:true}); assert.equal(h.calls.length,1); assert.equal(h.state.page,1); assert.equal(h.state.results.length,32); assert.ok(h.state.loadError); } finally {h.browse.unmount();}
});


test('series catalog starts with one page of newest series, independent of discovery', () => {
  const reservoir = Array.from({ length: 220 }, (_, index) => ({
    base_slug: `series-${index}`,
    title: `Series ${index}`,
  }));
  const seriesState = {
    results: [], sources: [], browseMode: null, page: 1, lastPageFull: false,
    loadingBrowse: false, loadError: '', previewFromHome: false, lastCatalogRefreshAt: 0,
  };
  let rendered = 0;
  const seed = createCatalogSeed({
    movieState: { results: [], metadataCache: {} },
    seriesState,
    getActiveTab: () => 'serien',
    getHomeData: () => ({ newMovies: [], latestSeries: reservoir, discoverySeries: [{ base_slug: 'popular' }] }),
    mergeFpMetadata: (_old, value) => value,
    fpMetadataPreloadItems: () => [],
    preloadTmdbMetadata() {},
    renderFpResults() {},
    refreshMovieFeatureCandidates() {},
    updateFpInfiniteState() {},
    recheckFpInfinite() {},
    renderSeriesResults() { rendered += 1; },
    renderSeriesCatalogHero() {},
    updateSeriesInfiniteState() {},
    recheckSeriesInfinite() {},
  });

  assert.equal(seed.series(), true);
  assert.equal(seriesState.browseMode, 'new');
  assert.equal(seriesState.results.length, 32);
  assert.equal(seriesState.results[0].base_slug, 'series-0');
  assert.equal(seriesState.results.at(-1).base_slug, 'series-31');
  assert.equal(reservoir.length, 220);
  assert.equal(rendered, 1);
});

test('series presentation checks Jellyfin only for the newly applied page', () => {
  const source = readFileSync(
    new URL('../../web/js/features/discovery/series-presentation.js', import.meta.url),
    'utf8',
  );
  assert.match(source, /refreshCatalogJellyfinStatus\(incoming\.map\(homeSeriesEntry\)/);
  assert.doesNotMatch(source, /refreshCatalogJellyfinStatus\(seriesState\.results\.map\(homeSeriesEntry\)/);
  const applyBody = source.split('function applySeriesResults', 2)[1]
    .split('function seriesStructureFingerprint', 1)[0];
  assert.doesNotMatch(applyBody, /recheckSeriesInfinite\(\)/);
});
