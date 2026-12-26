import{a_ as se,a$ as E,b0 as re}from"../workbench.js";const ne={light:{surface:"#dedfe2",track:"#c6c5c9",accent:"#3291FF",accentDeep:"#02458f",frostCenter:"#f9fafc",frostEdge:"#e2e4e9",text:"#1d1d1f",textMuted:"#6e6e75",well:"rgba(0, 0, 0, 0.055)"},dark:{surface:"#17181c",track:"#34353b",accent:"#3291FF",accentDeep:"#02458f",frostCenter:"#2a2c31",frostEdge:"#1c1d21",text:"#f5f5f7",textMuted:"#8d8d95",well:"rgba(255, 255, 255, 0.06)"}};function oe(m){const v=m.replace("#",""),t=parseInt(v.length===3?v.replace(/./g,"$&$&"):v.slice(0,6),16);return[(t>>16&255)/255,(t>>8&255)/255,(t&255)/255]}const ce=2.27;function ue(){return{size:[1,1],unit:1,devicePx:1,blurShift:0,center:[0,0],half:[1,1],radius:1,bevel:1,refract:0,mag:0,disp:0,blurC:.35,blurE:2.2,frost:0,rim:.55,caustic:.08,inner:.1,topRefl:.3,shOp:.12,shSoft:34,shOff:22,stretch:[1,1],shift:[0,0],frostCenter:[.98,.98,.99],frostEdge:[.89,.89,.91],surface:[.87,.87,.89],lensOn:1,lightDir:[0,-1],lightMix:0,light:[0,0,1,0],fgHide:0}}const le=new Float32Array([-1,1,0,1,-1,-1,0,0,1,1,1,1,-1,-1,0,0,1,-1,1,0,1,1,1,1]),fe=`#version 300 es
in vec2 aPos;
in vec2 aUv;
out vec2 vUv;
void main() {
  vUv = aUv;
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`,de=`#version 300 es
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
`,Z=["uSize","uUnit","uCenter","uStretch","uHalf","uRadius","uBevel","uRefract","uShift","uMag","uDisp","uBlurC","uBlurE","uBlurShift","uSurface","uTopRefl","uFrostCenter","uFrostEdge","uFrost","uInner","uLightDir","uLightMix","uDevicePx","uRim","uCaustic","uLight","uLensOn","uFgHide","uShSoft","uShOff","uShOp"];function J(){const m=document.createElement("canvas");return m.width=2,m.height=2,m}function ee(m){var t;const v=(t=m.closest("[data-theme]"))==null?void 0:t.getAttribute("data-theme");return v?v==="dark"?"dark":"light":document.documentElement.classList.contains("dark")?"dark":"light"}function U(m,v){const[t,S,R]=oe(v);m[0]=t,m[1]=S,m[2]=R}async function he(){const m=document.createElement("canvas"),v=m.getContext("webgl2",{alpha:!0,premultipliedAlpha:!0,antialias:!1,depth:!1,stencil:!1});if(!v)throw new Error("WebGL2 is not available");const t=v;let S=0,R=0,u,c=new Float32Array(0),L=!1;function A(){const e=(f,x)=>{const i=t.createShader(f);return t.shaderSource(i,x),t.compileShader(i),i},a=e(t.VERTEX_SHADER,fe),r=e(t.FRAGMENT_SHADER,de),s=t.createProgram();if(t.attachShader(s,a),t.attachShader(s,r),t.bindAttribLocation(s,0,"aPos"),t.bindAttribLocation(s,1,"aUv"),t.linkProgram(s),!t.getProgramParameter(s,t.LINK_STATUS)){if(t.isContextLost())return!1;for(const f of[a,r])t.getShaderParameter(f,t.COMPILE_STATUS)||console.warn("[liquid-glass] control shader failed to compile",t.getShaderInfoLog(f));throw new Error("The glass shader did not link")}t.useProgram(s),t.bindBuffer(t.ARRAY_BUFFER,t.createBuffer()),t.bufferData(t.ARRAY_BUFFER,le,t.STATIC_DRAW),t.enableVertexAttribArray(0),t.vertexAttribPointer(0,2,t.FLOAT,!1,16,0),t.enableVertexAttribArray(1),t.vertexAttribPointer(1,2,t.FLOAT,!1,16,8);const o=t.getUniformBlockIndex(s,"Lens");t.uniformBlockBinding(s,o,0);const l=t.getActiveUniforms(s,t.getUniformIndices(s,[...Z]),t.UNIFORM_OFFSET);return u=Object.fromEntries(Z.map((f,x)=>[f,l[x]/4])),c=new Float32Array(t.getActiveUniformBlockParameter(s,o,t.UNIFORM_BLOCK_DATA_SIZE)/4),t.bindBufferBase(t.UNIFORM_BUFFER,0,t.createBuffer()),t.bufferData(t.UNIFORM_BUFFER,c.byteLength,t.DYNAMIC_DRAW),t.uniform1i(t.getUniformLocation(s,"uBack"),0),t.uniform1i(t.getUniformLocation(s,"uFront"),1),t.disable(t.BLEND),t.disable(t.DEPTH_TEST),t.pixelStorei(t.UNPACK_FLIP_Y_WEBGL,!0),t.pixelStorei(t.UNPACK_PREMULTIPLY_ALPHA_WEBGL,!0),t.pixelStorei(t.UNPACK_COLORSPACE_CONVERSION_WEBGL,t.NONE),!0}L=A();function _(e,a,r,s){t.activeTexture(t.TEXTURE0+a);const o=r.width,l=r.height;e.tex?(t.bindTexture(t.TEXTURE_2D,e.tex),e.w!==o||e.h!==l?(t.texImage2D(t.TEXTURE_2D,0,t.RGBA8,t.RGBA,t.UNSIGNED_BYTE,r),e.w=o,e.h=l):t.texSubImage2D(t.TEXTURE_2D,0,0,0,t.RGBA,t.UNSIGNED_BYTE,r)):(e.tex=t.createTexture(),t.bindTexture(t.TEXTURE_2D,e.tex),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_WRAP_S,t.CLAMP_TO_EDGE),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_WRAP_T,t.CLAMP_TO_EDGE),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_MAG_FILTER,t.LINEAR),t.texParameteri(t.TEXTURE_2D,t.TEXTURE_MIN_FILTER,s?t.LINEAR_MIPMAP_LINEAR:t.LINEAR),t.texImage2D(t.TEXTURE_2D,0,t.RGBA8,t.RGBA,t.UNSIGNED_BYTE,r),e.w=o,e.h=l),s&&t.generateMipmap(t.TEXTURE_2D)}const h=new Set,C=window.matchMedia("(prefers-reduced-motion: reduce)");let b=0;const p=()=>{h.size===0||b||(b=requestAnimationFrame(K))};m.addEventListener("webglcontextlost",e=>{e.preventDefault(),L=!1}),m.addEventListener("webglcontextrestored",()=>{for(const e of h)e.bgTex={tex:null,w:0,h:0},e.fgTex={tex:null,w:0,h:0},e.dirty=!0;S=m.width,R=m.height,L=A(),p()});const I=new IntersectionObserver(e=>{if(h.size!==0){for(const a of e)for(const r of h)r.canvas===a.target&&(r.visible=a.isIntersecting,r.visible&&(r.dirty=!0));p()}}),O=()=>{h.size!==0&&(h.forEach(e=>e.dirty=!0),p())};new MutationObserver(O).observe(document.documentElement,{attributes:!0,attributeFilter:["data-theme"],subtree:!0});const k=()=>document.documentElement.className.split(/\s+/).filter(e=>e&&e!=="vera-theme-switching").join(" ");let P=k();new MutationObserver(()=>{const e=k();e!==P&&(P=e,O())}).observe(document.documentElement,{attributes:!0,attributeFilter:["class"]});function q(e,a){const r=Math.min(window.devicePixelRatio||1,2),s=Math.max(2,Math.round(a.width*r)),o=Math.max(2,Math.round(a.height*r));if(!(s===e.devW&&o===e.devH&&r===e.dpr)){e.devW=s,e.devH=o,e.dpr=r,e.canvas.width=s,e.canvas.height=o;for(const l of[e.bgCanvas,e.fgCanvas])l.width=s,l.height=o}}const D=200,z=320,G=e=>{var a;return!!((a=e.canvas.parentElement)!=null&&a.closest('[inert], [aria-hidden="true"]'))},N=(e,a,r,s)=>{const o=Math.max(0,Math.abs(e)-r),l=Math.max(0,Math.abs(a)-s),f=Math.hypot(o,l);if(f<=D)return 1;if(f>=z)return 0;const x=(f-D)/(z-D);return 1-x*x*(3-2*x)},d={x:0,y:0,active:!1,moved:!1,mix:0},X=e=>{if(!e.visible||G(e))return!1;const a=e.spec();if(!a.cursorLight)return!1;if(e.u.lightMix>0)return!0;const r=e.canvas.getBoundingClientRect(),s=d.x-(r.left+e.lensX*a.unit),o=d.y-(r.top+e.lensY*a.unit);return N(s,o,e.lensHx*a.unit,e.lensHy*a.unit)>0};window.addEventListener("pointermove",e=>{if(d.x=e.clientX,d.y=e.clientY,d.active=!0,h.size===0)return;let a=g.id!==-1;if(!a){for(const r of h)if(X(r)){a=!0;break}}a&&(d.moved=!0,p())},{passive:!0}),window.addEventListener("scroll",e=>{if(h.size===0)return;const a=e.target;let r=a===document||a===window;if(!r&&a instanceof Node){for(const s of h)if(s.visible&&(a.contains(s.canvas)||s.canvas.contains(a))){r=!0;break}}r&&(d.moved=!0,p())},{passive:!0,capture:!0}),document.documentElement.addEventListener("pointerleave",()=>{if(d.active=!1,h.size===0){d.mix=0;return}d.moved=!0,p()});for(const e of["pointerdown","pointerup","pointercancel"])window.addEventListener(e,p,{passive:!0,capture:!0});const g={x:0,y:0,over:null,id:-1};window.addEventListener("pointermove",e=>{h.size===0||e.pointerId!==g.id||(g.x=e.clientX,g.y=e.clientY,g.over=e.target)},{passive:!0,capture:!0}),window.addEventListener("pointerdown",e=>{h.size===0||e.button!==0||se.has(e)||(g.x=e.clientX,g.y=e.clientY,g.over=e.target,g.id=e.pointerId)},{passive:!0,capture:!0});const W=e=>{if(e.pointerId===g.id){g.id=-1;for(const a of h)a.light.press=!1}};window.addEventListener("pointerup",W,{passive:!0,capture:!0}),window.addEventListener("pointercancel",W,{passive:!0,capture:!0});const Y=e=>{if(h.size===0||e.key!==" "&&e.key!=="Enter")return;const a=e.type==="keydown";if(a&&e.repeat)return;const r=document.activeElement;for(const s of h){const o=s.canvas.parentElement,l=a&&!!r&&!!o&&(o.contains(r)||r.contains(o));l&&!s.light.key&&!s.light.press&&(s.light.x=s.light.y=0),s.light.key=l}p()};window.addEventListener("keydown",Y,!0),window.addEventListener("keyup",Y,!0),window.addEventListener("focusout",()=>{if(h.size!==0){for(const e of h)e.light.key=!1;p()}},!0);function ae(e,a,r,s){const o=e.light,l=e.u.light;if(e.lensHx>0&&g.id!==-1&&!o.press){const T=e.canvas.getBoundingClientRect(),j=T.left+e.lensX*a.unit,Q=T.top+e.lensY*a.unit,H=e.canvas.parentElement;Math.abs(g.x-j)<=e.lensHx*a.unit&&Math.abs(g.y-Q)<=e.lensHy*a.unit&&!!H&&g.over instanceof Node&&H.contains(g.over)&&!H.matches(':disabled, [data-disabled], [aria-disabled="true"]')&&(o.press=!0,o.x=g.x-j,o.y=g.y-Q)}const f=o.press||o.key,x=f?E.press:0;let i=!1;s?(o.glow.x=x,o.glow.v=0):i=re(o.glow,x,f?{omega:2*Math.PI/Math.max(E.rise,.01),zeta:Math.min(1,Math.max(.05,1-E.riseBounce))}:{omega:2*Math.PI/Math.max(E.fade,.01),zeta:1},r);const n=Math.min(1,Math.max(0,o.glow.x)),w=ee(e.canvas)==="dark"?E.strengthDark:E.strength,B=Math.min(Math.max(E.sizeMin,E.sizeMax),Math.max(E.sizeMin,E.size*2*Math.max(e.lensHx,e.lensHy)*a.unit)),y=n>0?[o.x/a.unit,o.y/a.unit,B/a.unit,n*Math.min(1,Math.max(0,w))]:[0,0,1,0],$=y[0]!==l[0]||y[1]!==l[1]||y[2]!==l[2]||y[3]!==l[3];if($)for(let T=0;T<4;T++)l[T]=y[T];return{changed:$,moving:i}}function V(e,a){if(!a.cursorLight||d.mix<=0){const w=e.u.lightMix===0;return e.u.lightMix=0,!w}const r=e.canvas.getBoundingClientRect(),s=d.x-(r.left+e.lensX*a.unit),o=d.y-(r.top+e.lensY*a.unit),l=N(s,o,e.lensHx*a.unit,e.lensHy*a.unit),f=d.mix*l,x=Math.hypot(s,o),i=f>0&&x>.5?Math.round(Math.atan2(o,s)*(360/Math.PI)):e.aim,n=f===e.u.lightMix&&(f===0||i===e.aim);return f>0&&i!==e.aim&&(e.aim=i,e.u.lightDir[0]=Math.cos(i*Math.PI/360),e.u.lightDir[1]=Math.sin(i*Math.PI/360)),e.u.lightMix=f,!n}function F(e){if(!L||!e.bgTex.tex||!e.fgTex.tex)return;(S<e.devW||R<e.devH)&&(S=m.width=Math.max(S,e.devW),R=m.height=Math.max(R,e.devH)),t.viewport(0,R-e.devH,e.devW,e.devH),t.activeTexture(t.TEXTURE0),t.bindTexture(t.TEXTURE_2D,e.bgTex.tex),t.activeTexture(t.TEXTURE1),t.bindTexture(t.TEXTURE_2D,e.fgTex.tex);const a=e.u;c.set(a.size,u.uSize),c[u.uUnit]=a.unit,c[u.uDevicePx]=a.devicePx,c[u.uBlurShift]=a.blurShift,c.set(a.center,u.uCenter),c.set(a.half,u.uHalf),c[u.uRadius]=a.radius,c[u.uBevel]=a.bevel,c[u.uRefract]=a.refract,c[u.uMag]=a.mag,c[u.uDisp]=a.disp,c[u.uBlurC]=a.blurC,c[u.uBlurE]=a.blurE,c[u.uFrost]=a.frost,c[u.uRim]=a.rim,c[u.uCaustic]=a.caustic,c[u.uInner]=a.inner,c[u.uTopRefl]=a.topRefl,c[u.uShOp]=a.shOp,c[u.uShSoft]=a.shSoft,c[u.uShOff]=a.shOff,c.set(a.stretch,u.uStretch),c.set(a.shift,u.uShift),c.set(a.frostCenter,u.uFrostCenter),c.set(a.frostEdge,u.uFrostEdge),c.set(a.surface,u.uSurface),c[u.uLensOn]=a.lensOn,c.set(a.lightDir,u.uLightDir),c[u.uLightMix]=a.lightMix,c.set(a.light,u.uLight),c[u.uFgHide]=a.fgHide,t.bufferSubData(t.UNIFORM_BUFFER,0,c),t.drawArrays(t.TRIANGLES,0,6),e.ctx.clearRect(0,0,e.devW,e.devH),e.ctx.drawImage(m,0,0,e.devW,e.devH,0,0,e.devW,e.devH)}function ie(e,a){const r=performance.now(),s=e.spec();q(e,s);const o=ee(e.canvas),l=ne[o],f=e.bgCanvas.getContext("2d"),x=e.fgCanvas.getContext("2d");for(const w of[f,x])w.setTransform(1,0,0,1,0,0),w.clearRect(0,0,e.devW,e.devH),w.setTransform(e.dpr,0,0,e.dpr,0,0);const i=s.draw(f,x,l,o);L&&(_(e.bgTex,0,e.bgCanvas,!0),_(e.fgTex,1,e.fgCanvas,!1));const n=e.u;n.size[0]=e.devW,n.size[1]=e.devH,n.unit=s.unit*e.dpr,n.devicePx=1/(s.unit*e.dpr),n.blurShift=Math.log2(Math.max(s.unit*e.dpr/ce,.001)),n.center[0]=i.x,n.center[1]=i.y,n.half[0]=Math.max(i.hx,.5),n.half[1]=Math.max(i.hy,.5),n.radius=Math.max(0,Math.min(i.radius,Math.min(i.hx,i.hy)-.5)),n.bevel=Math.max(i.bevel,1),n.refract=i.refract,n.mag=i.mag,n.disp=i.disp,n.blurC=i.blurCenter,n.blurE=i.blurEdge,n.frost=i.frost,n.rim=i.rim,n.caustic=i.caustic,n.inner=i.inner,n.topRefl=i.topRefl,n.shOp=i.shadowOpacity,n.shSoft=i.shadowSoftness,n.shOff=i.shadowOffset,n.stretch[0]=i.stretchX,n.stretch[1]=i.stretchY,n.shift[0]=i.shiftX,n.shift[1]=0,U(n.frostCenter,i.frostCenter??l.frostCenter),U(n.frostEdge,i.frostEdge??l.frostEdge),(a||!e.surface)&&(e.surface=getComputedStyle(e.canvas).getPropertyValue("--glass-surface").trim()||l.surface),U(n.surface,e.surface.startsWith("#")?e.surface:l.surface),n.lensOn=i.visible===!1?0:1,n.fgHide=s.fgUnderLens??0,e.lensX=i.x,e.lensY=i.y,e.lensHx=i.visible===!1?0:i.hx*i.stretchX,e.lensHy=i.visible===!1?0:i.hy*i.stretchY,V(e,s),F(e),e.renders++,e.renderMs+=performance.now()-r}let M=0;function K(e){var x;if(b=0,h.size===0){M=0;return}const a=M?Math.min((e-M)/1e3,1/30):1/60;M=e;let r=!1;for(const i of h)if(X(i)){r=!0;break}const s=d.active?1:0,o=d.mix;r?(d.mix=C.matches?s:d.mix+(s-d.mix)*Math.min(1,a*6),Math.abs(d.mix-s)<.002&&(d.mix=s)):d.mix=s;const l=d.moved||r&&d.mix!==o;d.moved=!1;let f=r&&d.mix!==s;for(const i of h){const n=i.spec(),w=((x=n.step)==null?void 0:x.call(n,a,C.matches))??!1;if(w&&(f=!0),!i.visible)continue;const B=ae(i,n,a,C.matches);if(B.moving&&(f=!0),w||i.dirty||n.alwaysRender){const y=i.dirty;i.dirty=!1,ie(i,y),n.alwaysRender&&(f=!0)}else l&&i.devW>0?(!G(i)&&n.cursorLight&&V(i,n)||B.changed)&&F(i):B.changed&&i.devW>0&&F(i)}f&&h.size>0?b=requestAnimationFrame(K):M=0}return{async createView(e,a){const r={canvas:e,ctx:e.getContext("2d",{willReadFrequently:!1}),spec:a,bgCanvas:J(),fgCanvas:J(),bgTex:{tex:null,w:0,h:0},fgTex:{tex:null,w:0,h:0},u:ue(),devW:0,devH:0,dpr:0,dirty:!0,visible:!0,surface:"",lensX:0,lensY:0,aim:9999,lensHx:0,lensHy:0,light:{glow:{x:0,v:0},x:0,y:0,press:!1,key:!1},renders:0,renderMs:0};return h.add(r),I.observe(e),q(r,a()),p(),{invalidate:()=>{r.dirty=!0,p()},stats:()=>({renders:r.renders,ms:r.renderMs}),dispose:()=>{h.delete(r),I.unobserve(e),t.deleteTexture(r.bgTex.tex),t.deleteTexture(r.fgTex.tex),r.bgTex={tex:null,w:0,h:0},r.fgTex={tex:null,w:0,h:0},h.size===0&&(b&&(cancelAnimationFrame(b),b=0),M=0)}}}}}let te=null;function xe(){return te??(te=he()),te}export{xe as getGlassRuntime};
