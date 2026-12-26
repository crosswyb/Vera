import{H as J,L as w,s as ee}from"../workbench.js";const te={light:{surface:"#dedfe2",track:"#c6c5c9",accent:"#3291FF",accentDeep:"#02458f",frostCenter:"#f9fafc",frostEdge:"#e2e4e9",text:"#1d1d1f",textMuted:"#6e6e75",well:"rgba(0, 0, 0, 0.055)"},dark:{surface:"#17181c",track:"#34353b",accent:"#3291FF",accentDeep:"#02458f",frostCenter:"#2a2c31",frostEdge:"#1c1d21",text:"#f5f5f7",textMuted:"#8d8d95",well:"rgba(255, 255, 255, 0.06)"}};function ae(g){const v=g.replace("#",""),t=parseInt(v.length===3?v.replace(/./g,"$&$&"):v.slice(0,6),16);return[(t>>16&255)/255,(t>>8&255)/255,(t&255)/255]}const ie=2.27;function se(){return{size:[1,1],unit:1,devicePx:1,blurShift:0,center:[0,0],half:[1,1],radius:1,bevel:1,refract:0,mag:0,disp:0,blurC:.35,blurE:2.2,frost:0,rim:.55,caustic:.08,inner:.1,topRefl:.3,shOp:.12,shSoft:34,shOff:22,stretch:[1,1],shift:[0,0],frostCenter:[.98,.98,.99],frostEdge:[.89,.89,.91],surface:[.87,.87,.89],lensOn:1,lightDir:[0,-1],lightMix:0,light:[0,0,1,0],fgHide:0}}const re=new Float32Array([-1,1,0,1,-1,-1,0,0,1,1,1,1,-1,-1,0,0,1,-1,1,0,1,1,1,1]),ne=`#version 300 es
in vec2 aPos;
in vec2 aUv;
out vec2 vUv;
void main() {
  vUv = aUv;
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`,oe=`#version 300 es
precision highp float;
precision highp int;
precision highp sampler2D;

layout( std140 ) uniform Lens {
  vec2 uSize;
  float uUnit;
  vec2 uCenter;
  vec2 uStretch;
  vec2 uHalf;
  float uRadius;
  float uBevel;
  float uRefract;
  vec2 uShift;
  float uMag;
  float uDisp;
  float uBlurC;
  float uBlurE;
  float uBlurShift;
  vec3 uSurface;
  float uTopRefl;
  vec3 uFrostCenter;
  vec3 uFrostEdge;
  float uFrost;
  float uInner;
  vec2 uLightDir;
  float uLightMix;
  float uDevicePx;
  float uRim;
  float uCaustic;
  vec4 uLight;
  float uLensOn;
  float uFgHide;
  float uShSoft;
  float uShOff;
  float uShOp;
};
uniform sampler2D uBack;
uniform sampler2D uFront;

in vec2 vUv;
out vec4 outColor;

vec2 px;
vec2 p;
vec2 st;
vec2 stBack;
vec4 baseTexel;
vec4 base;
vec2 local;
vec2 q;
float dist;
vec2 qH;
float h;
vec2 qHx;
vec2 qHy;
vec3 normal;
float depth;
float edge;
vec2 qDx;
vec2 qDy;
vec2 sdfDir;
vec2 refr;
vec2 origin;
vec2 magnified;
vec2 atG;
vec2 uvG;
float disp;
vec2 atR;
vec2 uvR;
vec2 stR;
float lod;
vec4 texelR;
vec2 uvGreen;
vec2 stG;
vec4 texelG;
vec2 atB;
vec2 uvB;
vec2 stB;
vec4 texelB;
vec3 glass;
float nx;
float up;
float left;
float right;
float down;
float lightCos;
float facing;
vec3 rimCol;
float away;
float lean;
float rimW;
float aa;
float mask;
vec2 stFg;
vec2 stFront;
vec4 fgTexel;
vec4 fg;
vec2 qNear;
vec2 qFar;
float keep;
vec4 col;

void main() {
  px = ( vec2( vUv.x, ( 1.0 - vUv.y ) ) * uSize );
  p = ( px / vec2( uUnit ) );
  st = vec2( vUv.x, vUv.y );
  stBack = st;
  baseTexel = texture( uBack, stBack );
  base = baseTexel;

  // The lens: this pixel from its centre, and how far outside its edge (negative inside)
  local = ( ( p - uCenter ) / uStretch );
  q = ( ( abs( local ) - uHalf ) + vec2( uRadius ) );
  dist = ( ( length( max( q, 0.0 ) ) + min( max( q.x, q.y ), 0.0 ) ) - uRadius );

  // Surface normal from the bevel height field (0 at the rim, 1 across the flat middle)
  qH = ( ( abs( local ) - uHalf ) + vec2( uRadius ) );
  h = sqrt( ( 1.0 - pow( ( 1.0 - pow( clamp( ( ( - ( ( length( max( qH, 0.0 ) ) + min( max( qH.x, qH.y ), 0.0 ) ) - uRadius ) ) / uBevel ), 0.0, 1.0 ), 0.7142857142857143 ) ), 2.0 ) ) );
  qHx = ( ( abs( ( local + vec2( 1.25, 0.0 ) ) ) - uHalf ) + vec2( uRadius ) );
  qHy = ( ( abs( ( local + vec2( 0.0, 1.25 ) ) ) - uHalf ) + vec2( uRadius ) );
  normal = normalize( vec3( ( - ( ( vec2( ( sqrt( ( 1.0 - pow( ( 1.0 - pow( clamp( ( ( - ( ( length( max( qHx, 0.0 ) ) + min( max( qHx.x, qHx.y ), 0.0 ) ) - uRadius ) ) / uBevel ), 0.0, 1.0 ), 0.7142857142857143 ) ), 2.0 ) ) ) - h ), ( sqrt( ( 1.0 - pow( ( 1.0 - pow( clamp( ( ( - ( ( length( max( qHy, 0.0 ) ) + min( max( qHy.x, qHy.y ), 0.0 ) ) - uRadius ) ) / uBevel ), 0.0, 1.0 ), 0.7142857142857143 ) ), 2.0 ) ) ) - h ) ) / vec2( 1.25 ) ) * vec2( 42.0 ) ) ), 1.0 ) );
  depth = clamp( ( 1.0 - h ), 0.0, 1.0 );
  edge = smoothstep( ( uBevel * 0.35 ), 0.0, ( - dist ) );
  qDx = ( ( abs( ( local + vec2( 1.25, 0.0 ) ) ) - uHalf ) + vec2( uRadius ) );
  qDy = ( ( abs( ( local + vec2( 0.0, 1.25 ) ) ) - uHalf ) + vec2( uRadius ) );
  sdfDir = normalize( vec2( ( ( ( length( max( qDx, 0.0 ) ) + min( max( qDx.x, qDx.y ), 0.0 ) ) - uRadius ) - dist ), ( ( ( length( max( qDy, 0.0 ) ) + min( max( qDy.x, qDy.y ), 0.0 ) ) - uRadius ) - dist ) ) );

  // Refraction with chromatic dispersion; the layers are read where nothing was drawn as the
  // surface the control sits on
  refr = ( - ( ( sdfDir * vec2( uRefract ) ) * vec2( pow( edge, 1.6 ) ) ) );
  origin = ( uCenter + uShift );
  magnified = ( local * vec2( ( 1.0 / ( ( uMag * h ) + 1.0 ) ) ) );
  atG = ( ( ( origin + magnified ) + refr ) * vec2( uUnit ) );
  uvG = clamp( vec2( ( atG.x / uSize.x ), ( 1.0 - ( atG.y / uSize.y ) ) ), vec2( 0.0005, 0.0005 ), vec2( 0.9995, 0.9995 ) );
  disp = ( uDisp * 0.35 );
  atR = ( ( ( origin + magnified ) + ( refr * vec2( ( disp + 1.0 ) ) ) ) * vec2( uUnit ) );
  uvR = clamp( vec2( ( atR.x / uSize.x ), ( 1.0 - ( atR.y / uSize.y ) ) ), vec2( 0.0005, 0.0005 ), vec2( 0.9995, 0.9995 ) );
  stR = uvR;
  lod = max( ( mix( uBlurC, uBlurE, pow( edge, 1.3 ) ) + uBlurShift ), 0.0 );
  texelR = textureLod( uBack, stR, lod );
  uvGreen = uvG;
  stG = uvGreen;
  texelG = textureLod( uBack, stG, lod );
  atB = ( ( ( origin + magnified ) + ( refr * vec2( ( 1.0 - disp ) ) ) ) * vec2( uUnit ) );
  uvB = clamp( vec2( ( atB.x / uSize.x ), ( 1.0 - ( atB.y / uSize.y ) ) ), vec2( 0.0005, 0.0005 ), vec2( 0.9995, 0.9995 ) );
  stB = uvB;
  texelB = textureLod( uBack, stB, lod );
  glass = vec3( ( texelR.xyz + ( vec3( ( 1.0 - texelR.w ) ) * uSurface ) ).x, ( texelG.xyz + ( vec3( ( 1.0 - texelG.w ) ) * uSurface ) ).y, ( texelB.xyz + ( vec3( ( 1.0 - texelB.w ) ) * uSurface ) ).z );

  // Top reflection
  nx = ( local.x / uHalf.x );
  glass = ( glass * pow( clamp( ( vec3( 1.0 ) - ( vec3( 1.0, 1.0, 0.72 ) * vec3( ( ( ( ( smoothstep( 0.75, -0.05, ( local.y / uHalf.y ) ) * ( ( nx * -0.12 ) + 1.0 ) ) * uTopRefl ) * 0.6 ) + 0.02 ) ) ) ), vec3( 0.0 ), vec3( 1.0 ) ), vec3( 0.45454545454545453 ) ) );

  // Frosted resting state
  glass = mix( glass, mix( uFrostCenter, uFrostEdge, pow( depth, 1.6 ) ), uFrost );

  // Inner shading
  up = clamp( ( - sdfDir.y ), 0.0, 1.0 );
  left = clamp( ( - sdfDir.x ), 0.0, 1.0 );
  right = clamp( sdfDir.x, 0.0, 1.0 );
  down = clamp( sdfDir.y, 0.0, 1.0 );
  glass = ( glass * vec3( pow( clamp( ( 1.0 - ( ( ( smoothstep( ( uBevel * -0.19 ), ( uBevel * -0.024 ), dist ) * ( ( ( up + ( left * 0.6 ) ) + ( right * 0.3 ) ) + ( down * 0.15 ) ) ) * uInner ) * 2.2 ) ), 0.0, 1.0 ), 0.45454545454545453 ) ) );
  glass = ( glass * vec3( pow( clamp( ( 1.0 - ( ( ( smoothstep( ( uBevel * -0.73 ), ( uBevel * -0.13 ), dist ) * left ) * uInner ) * 2.0 ) ), 0.0, 1.0 ), 0.45454545454545453 ) ) );
  glass = ( glass * vec3( pow( clamp( ( 1.0 - ( ( ( exp( ( - pow( ( ( dist + ( uBevel * 0.45 ) ) / ( uBevel * 0.26 ) ), 2.0 ) ) ) * ( ( ( ( right * 0.9 ) + ( up * 0.5 ) ) + ( left * 0.4 ) ) + ( down * 0.3 ) ) ) * uInner ) * 1.5 ) ), 0.0, 1.0 ), 0.45454545454545453 ) ) );

  // Rim light + fresnel. With a pointer on the page the rim faces the cursor instead: a bright
  // lit side and a faint cool bounce on the far side, so the highlight drifts a little as the
  // cursor moves. Only lean the fixed studio lighting toward the cursor (0.4): a full swing
  // reads as fake.
  lightCos = dot( sdfDir, uLightDir );
  facing = clamp( lightCos, 0.0, 1.0 );
  rimCol = mix( vec3( 1.0, 1.0, 1.0 ), mix( vec3( 0.82, 0.9, 1.08 ), vec3( 1.2, 0.95, 0.78 ), smoothstep( 0.1, -0.5, nx ) ), ( down * 0.6 ) );
  away = clamp( ( - lightCos ), 0.0, 1.0 );
  lean = ( uLightMix * 0.4 );
  rimCol = mix( rimCol, vec3( 0.12, 0.6, 1.2 ), ( mix( left, away, lean ) * 0.85 ) );
  rimW = max( ( uDevicePx * 1.1 ), 1.0 );
  glass = ( glass + ( rimCol * vec3( ( ( ( smoothstep( ( rimW * 1.6 ), 0.0, abs( ( dist + ( rimW * 1.8 ) ) ) ) * mix( ( ( ( ( pow( right, 2.0 ) * exp( ( - pow( ( local.y / 30.0 ), 2.0 ) ) ) ) * 0.9 ) + ( pow( down, 2.0 ) * 0.2 ) ) + ( pow( left, 2.0 ) * 0.55 ) ), ( ( pow( facing, 2.0 ) * 0.9 ) + ( pow( away, 2.0 ) * 0.55 ) ), lean ) ) * uRim ) + ( ( pow( clamp( ( 1.0 - normal.z ), 0.0, 1.0 ), 6.0 ) * mix( right, facing, lean ) ) * 0.02 ) ) ) ) );

  // Caustic
  glass = ( glass + ( vec3( 1.0, 0.92, 0.86 ) * vec3( ( ( smoothstep( 0.72, 0.98, depth ) * down ) * uCaustic ) ) ) );

  // Pointer light (LIGHT in engine.ts): white laid over the glass, strongest under the
  // pointer and falling off evenly to nothing at its radius.
  glass = mix( glass, vec3( 1.0, 1.0, 1.0 ), ( uLight.w * max( ( 1.0 - ( length( ( ( p - uCenter ) - uLight.xy ) ) / max( uLight.z, 0.001 ) ) ), 0.0 ) ) );

  // The edge of the lens, one pixel soft
  aa = max( fwidth( dist ), 0.0001 );
  mask = ( smoothstep( aa, ( - aa ), dist ) * uLensOn );

  // Foreground layer on top (optionally hidden inside the clear lens)
  stFg = vec2( vUv.x, vUv.y );
  stFront = stFg;
  fgTexel = texture( uFront, stFront );
  fg = ( fgTexel * vec4( ( 1.0 - ( ( mask * ( 1.0 - uFrost ) ) * uFgHide ) ) ) );

  // Glass drop shadow (tight + ambient), kept close to the glass and faded at the canvas border
  qNear = ( ( abs( ( local - vec2( 0.0, uShOff ) ) ) - uHalf ) + vec2( uRadius ) );
  qFar = ( ( abs( ( local - vec2( 0.0, ( uShOff * 1.6 ) ) ) ) - uHalf ) + vec2( uRadius ) );
  keep = pow( clamp( ( 1.0 - ( ( clamp( ( ( ( ( ( 1.0 - smoothstep( -6.0, uShSoft, ( ( length( max( qNear, 0.0 ) ) + min( max( qNear.x, qNear.y ), 0.0 ) ) - uRadius ) ) ) * uShOp ) + ( ( 1.0 - smoothstep( -10.0, ( uShSoft * 1.5 ), ( ( length( max( qFar, 0.0 ) ) + min( max( qFar.x, qFar.y ), 0.0 ) ) - uRadius ) ) ) * uShOp ) ) * ( ( smoothstep( -0.1, 0.9, ( local.y / uHalf.y ) ) * 0.92 ) + 0.08 ) ) * smoothstep( -4.0, 14.0, dist ) ), 0.0, 0.85 ) * smoothstep( 0.0, 14.0, min( min( px.x, px.y ), min( ( uSize.x - px.x ), ( uSize.y - px.y ) ) ) ) ) * uLensOn ) ), 0.0, 1.0 ), 0.45454545454545453 );

  // Outside the lens the backdrop under its shadow, inside it the glass, and the foreground over both
  col = ( fg + ( mix( vec4( ( base.xyz * vec3( keep ) ), ( base.w + ( ( 1.0 - base.w ) * ( 1.0 - keep ) ) ) ), vec4( clamp( glass, vec3( 0.0 ), vec3( 1.0 ) ), 1.0 ), mask ) * vec4( ( 1.0 - fg.w ) ) ) );
  outColor = max( vec4( col.xyz, col.w ), 0.0 );
}
`,V=["uSize","uUnit","uCenter","uStretch","uHalf","uRadius","uBevel","uRefract","uShift","uMag","uDisp","uBlurC","uBlurE","uBlurShift","uSurface","uTopRefl","uFrostCenter","uFrostEdge","uFrost","uInner","uLightDir","uLightMix","uDevicePx","uRim","uCaustic","uLight","uLensOn","uFgHide","uShSoft","uShOff","uShOp"];function K(){const g=document.createElement("canvas");return g.width=2,g.height=2,g}function $(g){var t;const v=(t=g.closest("[data-theme]"))==null?void 0:t.getAttribute("data-theme");return v?v==="dark"?"dark":"light":document.documentElement.classList.contains("dark")?"dark":"light"}function H(g,v){const[t,T,R]=ae(v);g[0]=t,g[1]=T,g[2]=R}async function ce(){const g=document.createElement("canvas"),v=g.getContext("webgl2",{alpha:!0,premultipliedAlpha:!0,antialias:!1,depth:!1,stencil:!1});if(!v)throw new Error("WebGL2 is not available");const t=v;let T=0,R=0,u,c=new Float32Array(0),B=!1;function U(){const e=(m,f)=>{const i=t.createShader(m);return t.shaderSource(i,f),t.compileShader(i),i},a=e(t.VERTEX_SHADER,ne),s=e(t.FRAGMENT_SHADER,oe),r=t.createProgram();if(t.attachShader(r,a),t.attachShader(r,s),t.bindAttribLocation(r,0,"aPos"),t.bindAttribLocation(r,1,"aUv"),t.linkProgram(r),!t.getProgramParameter(r,t.LINK_STATUS)){if(t.isContextLost())return!1;for(const m of[a,s])t.getShaderParameter(m,t.COMPILE_STATUS)||console.warn("[liquid-glass] control shader failed to compile",t.getShaderInfoLog(m));throw new Error("The glass shader did not link")}t.useProgram(r),t.bindBuffer(t.ARRAY_BUFFER,t.createBuffer()),t.bufferData(t.ARRAY_BUFFER,re,t.STATIC_DRAW),t.enableVertexAttribArray(0),t.vertexAttribPointer(0,2,t.FLOAT,!1,16,0),t.enableVertexAttribArray(1),t.vertexAttribPointer(1,2,t.FLOAT,!1,16,8);const o=t.getUniformBlockIndex(r,"Lens");t.uniformBlockBinding(r,o,0);const l=t.getActiveUniforms(r,t.getUniformIndices(r,[...V]),t.UNIFORM_OFFSET);return u=Object.fromEntries(V.map((m,f)=>[m,l[f]/4])),c=new Float32Array(t.getActiveUniformBlockParameter(r,o,t.UNIFORM_BLOCK_DATA_SIZE)/4),t.bindBufferBase(t.UNIFORM_BUFFER,0,t.createBuffer()),t.bufferData(t.UNIFORM_BUFFER,c.byteLength,t.DYNAMIC_DRAW),t.uniform1i(t.getUniformLocation(r,"uBack"),0),t.uniform1i(t.getUniformLocation(r,"uFront"),1),t.disable(t.BLEND),t.disable(t.DEPTH_TEST),t.pixelStorei(t.UNPACK_FLIP_Y_WEBGL,!0),t.pixelStorei(t.UNPACK_PREMULTIPLY_ALPHA_WEBGL,!0),t.pixelStorei(t.UNPACK_COLORSPACE_CONVERSION_WEBGL,t.NONE),!0}B=U();function A(e,a,s,r){t.activeTexture(t.TEXTURE0+a);const o=s.width,l=s.height;e.tex?(t.bindTexture(t.TEXTURE_2D,e.tex),e.w!==o||e.h!==l?(t.texImage2D(t.TEXTURE_2D,0,t.RGBA8,t.RGBA,t.UNSIGNED_BYTE,s),e.w=o,e.h=l):t.texSubImage2D(t.TEXTURE_2D,0,0,0,t.RGBA,t.UNSIGNED_BYTE,s)):(e.tex=t.createTexture(),t.bindTexture(t.TEXTURE_2D,e.tex),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_WRAP_S,t.CLAMP_TO_EDGE),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_WRAP_T,t.CLAMP_TO_EDGE),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_MAG_FILTER,t.LINEAR),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_MIN_FILTER,r?t.LINEAR_MIPMAP_LINEAR:t.LINEAR),t.texImage2D(t.TEXTURE_2D,0,t.RGBA8,t.RGBA,t.UNSIGNED_BYTE,s),e.w=o,e.h=l),r&&t.generateMipmap(t.TEXTURE_2D)}const d=new Set,D=window.matchMedia("(prefers-reduced-motion: reduce)");let b=0;const p=()=>{d.size===0||b||(b=requestAnimationFrame(G))};g.addEventListener("webglcontextlost",e=>{e.preventDefault(),B=!1}),g.addEventListener("webglcontextrestored",()=>{for(const e of d)e.bgTex={tex:null,w:0,h:0},e.fgTex={tex:null,w:0,h:0},e.dirty=!0;T=g.width,R=g.height,B=U(),p()});const _=new IntersectionObserver(e=>{if(d.size!==0){for(const a of e)for(const s of d)s.canvas===a.target&&(s.visible=a.isIntersecting,s.visible&&(s.dirty=!0));p()}}),I=()=>{d.size!==0&&(d.forEach(e=>e.dirty=!0),p())};new MutationObserver(I).observe(document.documentElement,{attributes:!0,attributeFilter:["data-theme"],subtree:!0});const O=e=>e.includes("vera-theme-switching")?e.replace(/\bvera-theme-switching\b/g,"").replace(/\s+/g," ").trim():e;let k=O(document.documentElement.className);new MutationObserver(()=>{const e=O(document.documentElement.className);e!==k&&(k=e,I())}).observe(document.documentElement,{attributes:!0,attributeFilter:["class"]});function P(e,a){const s=Math.min(window.devicePixelRatio||1,2),r=Math.max(2,Math.round(a.width*s)),o=Math.max(2,Math.round(a.height*s));if(!(r===e.devW&&o===e.devH&&s===e.dpr)){e.devW=r,e.devH=o,e.dpr=s,e.canvas.width=r,e.canvas.height=o;for(const l of[e.bgCanvas,e.fgCanvas])l.width=r,l.height=o}}const h={x:0,y:0,active:!1,moved:!1,mix:0};window.addEventListener("pointermove",e=>{h.x=e.clientX,h.y=e.clientY,h.active=!0,d.size!==0&&(h.moved=!0,p())},{passive:!0}),window.addEventListener("scroll",()=>{d.size!==0&&(h.moved=!0,p())},{passive:!0,capture:!0}),document.documentElement.addEventListener("pointerleave",()=>{if(h.active=!1,d.size===0){h.mix=0;return}h.moved=!0,p()});for(const e of["pointerdown","pointerup","pointercancel","pointerout"])window.addEventListener(e,p,{passive:!0,capture:!0});const x={x:0,y:0,over:null,id:-1};window.addEventListener("pointermove",e=>{d.size===0||e.pointerId!==x.id||(x.x=e.clientX,x.y=e.clientY,x.over=e.target)},{passive:!0,capture:!0}),window.addEventListener("pointerdown",e=>{d.size===0||e.button!==0||J.has(e)||(x.x=e.clientX,x.y=e.clientY,x.over=e.target,x.id=e.pointerId)},{passive:!0,capture:!0});const q=e=>{if(e.pointerId===x.id){x.id=-1;for(const a of d)a.light.press=!1}};window.addEventListener("pointerup",q,{passive:!0,capture:!0}),window.addEventListener("pointercancel",q,{passive:!0,capture:!0});const z=e=>{if(d.size===0||e.key!==" "&&e.key!=="Enter")return;const a=e.type==="keydown";if(a&&e.repeat)return;const s=document.activeElement;for(const r of d){const o=r.canvas.parentElement,l=a&&!!s&&!!o&&(o.contains(s)||s.contains(o));l&&!r.light.key&&!r.light.press&&(r.light.x=r.light.y=0),r.light.key=l}p()};window.addEventListener("keydown",z,!0),window.addEventListener("keyup",z,!0),window.addEventListener("focusout",()=>{if(d.size!==0){for(const e of d)e.light.key=!1;p()}},!0);function Q(e,a,s,r){const o=e.light,l=e.u.light;if(e.lensHx>0&&x.id!==-1&&!o.press){const y=e.canvas.getBoundingClientRect(),W=y.left+e.lensX*a.unit,Y=y.top+e.lensY*a.unit,F=e.canvas.parentElement;Math.abs(x.x-W)<=e.lensHx*a.unit&&Math.abs(x.y-Y)<=e.lensHy*a.unit&&!!F&&x.over instanceof Node&&F.contains(x.over)&&!F.matches(':disabled, [data-disabled], [aria-disabled="true"]')&&(o.press=!0,o.x=x.x-W,o.y=x.y-Y)}const m=o.press||o.key,f=m?w.press:0;let i=!1;r?(o.glow.x=f,o.glow.v=0):i=ee(o.glow,f,m?{omega:2*Math.PI/Math.max(w.rise,.01),zeta:Math.min(1,Math.max(.05,1-w.riseBounce))}:{omega:2*Math.PI/Math.max(w.fade,.01),zeta:1},s);const n=Math.min(1,Math.max(0,o.glow.x)),E=$(e.canvas)==="dark"?w.strengthDark:w.strength,M=Math.min(Math.max(w.sizeMin,w.sizeMax),Math.max(w.sizeMin,w.size*2*Math.max(e.lensHx,e.lensHy)*a.unit)),L=n>0?[o.x/a.unit,o.y/a.unit,M/a.unit,n*Math.min(1,Math.max(0,E))]:[0,0,1,0],X=L[0]!==l[0]||L[1]!==l[1]||L[2]!==l[2]||L[3]!==l[3];if(X)for(let y=0;y<4;y++)l[y]=L[y];return{changed:X,moving:i}}function N(e,a){const s=e.canvas.getBoundingClientRect(),r=h.x-(s.left+e.lensX*a.unit),o=h.y-(s.top+e.lensY*a.unit),m=Math.hypot(r,o)>.5?Math.round(Math.atan2(o,r)*(360/Math.PI)):e.aim,f=a.cursorLight?h.mix:0,i=f===e.u.lightMix&&(f===0||m===e.aim);return m!==e.aim&&(e.aim=m,e.u.lightDir[0]=Math.cos(m*Math.PI/360),e.u.lightDir[1]=Math.sin(m*Math.PI/360)),e.u.lightMix=f,!i}function C(e){if(!B||!e.bgTex.tex||!e.fgTex.tex)return;(T<e.devW||R<e.devH)&&(T=g.width=Math.max(T,e.devW),R=g.height=Math.max(R,e.devH)),t.viewport(0,R-e.devH,e.devW,e.devH),t.activeTexture(t.TEXTURE0),t.bindTexture(t.TEXTURE_2D,e.bgTex.tex),t.activeTexture(t.TEXTURE1),t.bindTexture(t.TEXTURE_2D,e.fgTex.tex);const a=e.u;c.set(a.size,u.uSize),c[u.uUnit]=a.unit,c[u.uDevicePx]=a.devicePx,c[u.uBlurShift]=a.blurShift,c.set(a.center,u.uCenter),c.set(a.half,u.uHalf),c[u.uRadius]=a.radius,c[u.uBevel]=a.bevel,c[u.uRefract]=a.refract,c[u.uMag]=a.mag,c[u.uDisp]=a.disp,c[u.uBlurC]=a.blurC,c[u.uBlurE]=a.blurE,c[u.uFrost]=a.frost,c[u.uRim]=a.rim,c[u.uCaustic]=a.caustic,c[u.uInner]=a.inner,c[u.uTopRefl]=a.topRefl,c[u.uShOp]=a.shOp,c[u.uShSoft]=a.shSoft,c[u.uShOff]=a.shOff,c.set(a.stretch,u.uStretch),c.set(a.shift,u.uShift),c.set(a.frostCenter,u.uFrostCenter),c.set(a.frostEdge,u.uFrostEdge),c.set(a.surface,u.uSurface),c[u.uLensOn]=a.lensOn,c.set(a.lightDir,u.uLightDir),c[u.uLightMix]=a.lightMix,c.set(a.light,u.uLight),c[u.uFgHide]=a.fgHide,t.bufferSubData(t.UNIFORM_BUFFER,0,c),t.drawArrays(t.TRIANGLES,0,6),e.ctx.clearRect(0,0,e.devW,e.devH),e.ctx.drawImage(g,0,0,e.devW,e.devH,0,0,e.devW,e.devH)}function Z(e,a){const s=performance.now(),r=e.spec();P(e,r);const o=$(e.canvas),l=te[o],m=e.bgCanvas.getContext("2d"),f=e.fgCanvas.getContext("2d");for(const E of[m,f])E.setTransform(1,0,0,1,0,0),E.clearRect(0,0,e.devW,e.devH),E.setTransform(e.dpr,0,0,e.dpr,0,0);const i=r.draw(m,f,l,o);B&&(A(e.bgTex,0,e.bgCanvas,!0),A(e.fgTex,1,e.fgCanvas,!1));const n=e.u;n.size[0]=e.devW,n.size[1]=e.devH,n.unit=r.unit*e.dpr,n.devicePx=1/(r.unit*e.dpr),n.blurShift=Math.log2(Math.max(r.unit*e.dpr/ie,.001)),n.center[0]=i.x,n.center[1]=i.y,n.half[0]=Math.max(i.hx,.5),n.half[1]=Math.max(i.hy,.5),n.radius=Math.max(0,Math.min(i.radius,Math.min(i.hx,i.hy)-.5)),n.bevel=Math.max(i.bevel,1),n.refract=i.refract,n.mag=i.mag,n.disp=i.disp,n.blurC=i.blurCenter,n.blurE=i.blurEdge,n.frost=i.frost,n.rim=i.rim,n.caustic=i.caustic,n.inner=i.inner,n.topRefl=i.topRefl,n.shOp=i.shadowOpacity,n.shSoft=i.shadowSoftness,n.shOff=i.shadowOffset,n.stretch[0]=i.stretchX,n.stretch[1]=i.stretchY,n.shift[0]=i.shiftX,n.shift[1]=0,H(n.frostCenter,i.frostCenter??l.frostCenter),H(n.frostEdge,i.frostEdge??l.frostEdge),(a||!e.surface)&&(e.surface=getComputedStyle(e.canvas).getPropertyValue("--glass-surface").trim()||l.surface),H(n.surface,e.surface.startsWith("#")?e.surface:l.surface),n.lensOn=i.visible===!1?0:1,n.fgHide=r.fgUnderLens??0,e.lensX=i.x,e.lensY=i.y,e.lensHx=i.visible===!1?0:i.hx*i.stretchX,e.lensHy=i.visible===!1?0:i.hy*i.stretchY,N(e,r),C(e),e.renders++,e.renderMs+=performance.now()-s}let S=0;function G(e){var m;if(b=0,d.size===0){S=0;return}const a=S?Math.min((e-S)/1e3,1/30):1/60;S=e;const s=h.active?1:0,r=h.mix;h.mix=D.matches?s:h.mix+(s-h.mix)*Math.min(1,a*6),Math.abs(h.mix-s)<.002&&(h.mix=s);const o=h.moved||h.mix!==r;h.moved=!1;let l=h.mix!==s;for(const f of d){const i=f.spec(),n=((m=i.step)==null?void 0:m.call(i,a,D.matches))??!1;if(n&&(l=!0),!f.visible)continue;const E=Q(f,i,a,D.matches);if(E.moving&&(l=!0),n||f.dirty||i.alwaysRender){const M=f.dirty;f.dirty=!1,Z(f,M),i.alwaysRender&&(l=!0)}else if(o&&f.devW>0){const M=f.spec();(M.cursorLight&&N(f,M)||E.changed)&&C(f)}else E.changed&&f.devW>0&&C(f)}l&&d.size>0?b=requestAnimationFrame(G):S=0}return{async createView(e,a){const s={canvas:e,ctx:e.getContext("2d",{willReadFrequently:!1}),spec:a,bgCanvas:K(),fgCanvas:K(),bgTex:{tex:null,w:0,h:0},fgTex:{tex:null,w:0,h:0},u:se(),devW:0,devH:0,dpr:0,dirty:!0,visible:!0,surface:"",lensX:0,lensY:0,aim:9999,lensHx:0,lensHy:0,light:{glow:{x:0,v:0},x:0,y:0,press:!1,key:!1},renders:0,renderMs:0};return d.add(s),_.observe(e),P(s,a()),p(),{invalidate:()=>{s.dirty=!0,p()},stats:()=>({renders:s.renders,ms:s.renderMs}),dispose:()=>{d.delete(s),_.unobserve(e),t.deleteTexture(s.bgTex.tex),t.deleteTexture(s.fgTex.tex),s.bgTex={tex:null,w:0,h:0},s.fgTex={tex:null,w:0,h:0},d.size===0&&(b&&(cancelAnimationFrame(b),b=0),S=0)}}}}}let j=null;function fe(){return j??(j=ce()),j}export{fe as getGlassRuntime};
