/* hall engine — a small zero-dependency WebGL2 renderer.
 *
 * Forward PBR-ish shading (GGX + procedural studio environment), one shadowed
 * key light, MSAA, depth of field, bloom, ACES tone mapping. Geometry is built
 * in code (rounded boxes, lathes, planes) and drawn instanced. Text comes from
 * 2D canvases uploaded into texture arrays.
 */
(function (global) {
'use strict';

/* ------------------------------------------------------------------ math */
function m4() { const m = new Float32Array(16); m[0] = m[5] = m[10] = m[15] = 1; return m; }

function mul(o, a, b) {
  const a00 = a[0], a01 = a[1], a02 = a[2], a03 = a[3], a10 = a[4], a11 = a[5], a12 = a[6], a13 = a[7];
  const a20 = a[8], a21 = a[9], a22 = a[10], a23 = a[11], a30 = a[12], a31 = a[13], a32 = a[14], a33 = a[15];
  for (let i = 0; i < 4; i++) {
    const b0 = b[i * 4], b1 = b[i * 4 + 1], b2 = b[i * 4 + 2], b3 = b[i * 4 + 3];
    o[i * 4] = a00 * b0 + a10 * b1 + a20 * b2 + a30 * b3;
    o[i * 4 + 1] = a01 * b0 + a11 * b1 + a21 * b2 + a31 * b3;
    o[i * 4 + 2] = a02 * b0 + a12 * b1 + a22 * b2 + a32 * b3;
    o[i * 4 + 3] = a03 * b0 + a13 * b1 + a23 * b2 + a33 * b3;
  }
  return o;
}

/* T * Ry * Rx * Rz * S */
function compose(o, p, r, s) {
  const cx = Math.cos(r[0]), sx = Math.sin(r[0]), cy = Math.cos(r[1]), sy = Math.sin(r[1]);
  const cz = Math.cos(r[2]), sz = Math.sin(r[2]);
  o[0] = (cy * cz + sy * sx * sz) * s[0]; o[1] = (cx * sz) * s[0]; o[2] = (-sy * cz + cy * sx * sz) * s[0]; o[3] = 0;
  o[4] = (-cy * sz + sy * sx * cz) * s[1]; o[5] = (cx * cz) * s[1]; o[6] = (sy * sz + cy * sx * cz) * s[1]; o[7] = 0;
  o[8] = (sy * cx) * s[2]; o[9] = (-sx) * s[2]; o[10] = (cy * cx) * s[2]; o[11] = 0;
  o[12] = p[0]; o[13] = p[1]; o[14] = p[2]; o[15] = 1;
  return o;
}

function perspective(o, fovy, aspect, near, far) {
  const f = 1 / Math.tan(fovy / 2);
  o.fill(0);
  o[0] = f / aspect; o[5] = f; o[10] = (far + near) / (near - far); o[11] = -1;
  o[14] = 2 * far * near / (near - far);
  return o;
}

function ortho(o, l, r, b, t, n, f) {
  o.fill(0);
  o[0] = 2 / (r - l); o[5] = 2 / (t - b); o[10] = -2 / (f - n);
  o[12] = -(r + l) / (r - l); o[13] = -(t + b) / (t - b); o[14] = -(f + n) / (f - n); o[15] = 1;
  return o;
}

function norm3(v) { const l = Math.hypot(v[0], v[1], v[2]) || 1; return [v[0] / l, v[1] / l, v[2] / l]; }
function cross(a, b) { return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]; }

function lookAt(o, eye, target, up) {
  const z = norm3([eye[0] - target[0], eye[1] - target[1], eye[2] - target[2]]);
  const x = norm3(cross(up, z)), y = cross(z, x);
  o[0] = x[0]; o[1] = y[0]; o[2] = z[0]; o[3] = 0;
  o[4] = x[1]; o[5] = y[1]; o[6] = z[1]; o[7] = 0;
  o[8] = x[2]; o[9] = y[2]; o[10] = z[2]; o[11] = 0;
  o[12] = -(x[0] * eye[0] + x[1] * eye[1] + x[2] * eye[2]);
  o[13] = -(y[0] * eye[0] + y[1] * eye[1] + y[2] * eye[2]);
  o[14] = -(z[0] * eye[0] + z[1] * eye[1] + z[2] * eye[2]);
  o[15] = 1;
  return o;
}

function srgb(c) {
  if (typeof c === 'string') {
    const h = c.replace('#', '');
    const n = parseInt(h.length === 3 ? h.replace(/./g, '$&$&') : h, 16);
    c = [(n >> 16 & 255) / 255, (n >> 8 & 255) / 255, (n & 255) / 255];
  }
  return [Math.pow(c[0], 2.2), Math.pow(c[1], 2.2), Math.pow(c[2], 2.2)];
}

/* -------------------------------------------------------------- geometry */
/* vertex layout: pos(3) normal(3) uv(2) */
function axisCoords(half, r, k) {
  if (r <= 0 || k <= 0) return [-half, half];
  const inner = half - r, out = [];
  for (let i = k; i >= 1; i--) out.push(-(inner + r * Math.tan(Math.PI / 4 * i / k)));
  out.push(-inner, inner);
  for (let i = 1; i <= k; i++) out.push(inner + r * Math.tan(Math.PI / 4 * i / k));
  return out;
}

const FACES = [ /* [uAxis, uSign, vAxis, vSign, wAxis, wSign]; u x v = outward normal */
  [2, -1, 1, 1, 0, 1], [2, 1, 1, 1, 0, -1],
  [0, 1, 2, -1, 1, 1], [0, 1, 2, 1, 1, -1],
  [0, 1, 1, 1, 2, 1], [0, -1, 1, 1, 2, -1],
];

function rboxData(w, h, d, r, k) {
  const half = [w / 2, h / 2, d / 2];
  r = Math.min(r || 0, Math.min(half[0], half[1], half[2]) * 0.999);
  k = r > 0 ? (k == null ? 3 : k) : 0;
  const v = [], idx = [];
  for (const f of FACES) {
    const cu = axisCoords(half[f[0]], r, k), cv = axisCoords(half[f[2]], r, k);
    const base = v.length / 8, nu = cu.length, nv = cv.length;
    for (let j = 0; j < nv; j++) for (let i = 0; i < nu; i++) {
      const p = [0, 0, 0];
      p[f[0]] = f[1] * cu[i]; p[f[2]] = f[3] * cv[j]; p[f[4]] = f[5] * half[f[4]];
      let n = [0, 0, 0], q = p;
      if (r > 0) {
        const inn = [0, 1, 2].map((a) => Math.max(-(half[a] - r), Math.min(half[a] - r, p[a])));
        n = norm3([p[0] - inn[0], p[1] - inn[1], p[2] - inn[2]]);
        q = [inn[0] + n[0] * r, inn[1] + n[1] * r, inn[2] + n[2] * r];
      } else n[f[4]] = f[5];
      v.push(q[0], q[1], q[2], n[0], n[1], n[2], cu[i] / (2 * half[f[0]]) + 0.5, cv[j] / (2 * half[f[2]]) + 0.5);
    }
    for (let j = 0; j < nv - 1; j++) for (let i = 0; i < nu - 1; i++) {
      const a = base + j * nu + i, b = a + 1, c = a + nu, e = c + 1;
      idx.push(a, b, e, a, e, c);
    }
  }
  return { v, idx };
}

/* profile: [[radius, y], ...] walking up the outside; hard edge where the profile turns sharply */
function latheData(pts, seg) {
  seg = seg || 40;
  const sn = [];
  for (let i = 0; i < pts.length - 1; i++) {
    const dr = pts[i + 1][0] - pts[i][0], dy = pts[i + 1][1] - pts[i][1], l = Math.hypot(dr, dy) || 1;
    sn.push([dy / l, -dr / l]);
  }
  const smooth = (a, b) => a >= 0 && b < sn.length && sn[a][0] * sn[b][0] + sn[a][1] * sn[b][1] > 0.8;
  const avg = (a, b) => { const x = sn[a][0] + sn[b][0], y = sn[a][1] + sn[b][1], l = Math.hypot(x, y) || 1; return [x / l, y / l]; };
  const v = [], idx = [];
  let len = 0; const total = pts.reduce((s, p, i) => i ? s + Math.hypot(p[0] - pts[i - 1][0], p[1] - pts[i - 1][1]) : 0, 0) || 1;
  for (let i = 0; i < sn.length; i++) {
    const n0 = smooth(i - 1, i) ? avg(i - 1, i) : sn[i], n1 = smooth(i, i + 1) ? avg(i, i + 1) : sn[i];
    const l0 = len; len += Math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]);
    const base = v.length / 8;
    for (let ring = 0; ring < 2; ring++) {
      const p = pts[i + ring], n = ring ? n1 : n0, vv = (ring ? len : l0) / total;
      for (let j = 0; j <= seg; j++) {
        const t = j / seg * Math.PI * 2, c = Math.cos(t), s = Math.sin(t);
        v.push(p[0] * c, p[1], p[0] * s, n[0] * c, n[1], n[0] * s, j / seg, vv);
      }
    }
    for (let j = 0; j < seg; j++) {
      const a = base + j, b = base + seg + 1 + j;
      idx.push(a, b, a + 1, a + 1, b, b + 1);
    }
  }
  return { v, idx };
}

/* plane in XY facing +Z; origin at centre, or at the bottom edge when fromBottom */
function planeData(w, h, sy, fromBottom) {
  sy = sy || 1;
  const v = [], idx = [], y0 = fromBottom ? 0 : -h / 2;
  for (let j = 0; j <= sy; j++) {
    const t = j / sy;
    v.push(-w / 2, y0 + h * t, 0, 0, 0, 1, 0, t, w / 2, y0 + h * t, 0, 0, 0, 1, 1, t);
  }
  for (let j = 0; j < sy; j++) { const a = j * 2; idx.push(a, a + 1, a + 3, a, a + 3, a + 2); }
  return { v, idx };
}

/* --------------------------------------------------------------- shaders */
const VS = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec3 aNor;
layout(location=2) in vec2 aUv;
layout(location=3) in vec4 aM0;
layout(location=4) in vec4 aM1;
layout(location=5) in vec4 aM2;
layout(location=6) in vec4 aM3;
layout(location=7) in vec4 aCol;
layout(location=8) in vec4 aMat;
layout(location=9) in vec4 aUvr;
layout(location=10) in vec4 aMisc;
uniform mat4 uVP;
out vec3 vW; out vec3 vN; out vec2 vUv; out vec2 vUv0;
flat out vec4 vCol; flat out vec4 vMat; flat out vec4 vMisc; flat out vec4 vUvr;
void main() {
  vec3 p = aPos, n = aNor;
  if (aMisc.y != 0.0) {
    float k = aMisc.y, a = p.y * k, s = sin(a), c = cos(a);
    p = vec3(p.x, s / k, (1.0 - c) / k) + vec3(0.0, -s, c) * p.z;
    n = vec3(n.x, n.y * c - n.z * s, n.y * s + n.z * c);
  }
  mat4 m = mat4(aM0, aM1, aM2, aM3);
  vec4 w = m * vec4(p, 1.0);
  vec3 s2 = vec3(dot(aM0.xyz, aM0.xyz), dot(aM1.xyz, aM1.xyz), dot(aM2.xyz, aM2.xyz));
  vN = mat3(m) * (n / max(s2, vec3(1e-9)));
  vW = w.xyz; vUv0 = aUv; vUv = aUv * aUvr.zw + aUvr.xy;
  vCol = aCol; vMat = aMat; vMisc = aMisc; vUvr = aUvr;
  gl_Position = uVP * w;
}`;

const FS_SHADOW = `#version 300 es
precision highp float;
precision highp sampler2DArray;
in vec2 vUv; flat in vec4 vMat; flat in vec4 vCol;
uniform sampler2DArray uTex; uniform float uCut;
out vec4 o;
void main() {
  if (uCut > 0.5 && vMat.w >= 0.0 && texture(uTex, vec3(vUv, vMat.w)).a * vCol.a < 0.5) discard;
  o = vec4(1.0);
}`;

const FS = `#version 300 es
precision highp float;
precision highp sampler2DArray;
precision highp sampler2DShadow;
in vec3 vW; in vec3 vN; in vec2 vUv; in vec2 vUv0;
flat in vec4 vCol; flat in vec4 vMat; flat in vec4 vMisc; flat in vec4 vUvr;
uniform vec3 uCam;
uniform vec3 uKeyDir, uKeyCol, uFillDir, uFillCol, uSky, uGround;
uniform vec4 uBoxDir[3]; uniform vec3 uBoxCol[3];
uniform mat4 uLVP; uniform sampler2DShadow uShadow; uniform vec4 uShP;
uniform sampler2DArray uTex; uniform float uCut;
uniform vec3 uFogCol; uniform vec3 uFogP;
uniform vec4 uPtPos[8]; uniform vec4 uPtCol[8]; uniform vec4 uPtDir[8]; uniform int uPtN;
uniform float uAmb;
out vec4 o;

float ign(vec2 p) { return fract(52.9829189 * fract(dot(p, vec2(0.06711056, 0.00583715)))); }
float h31(vec3 p) { p = fract(p * 0.3183099 + 0.1); p *= 17.0; return fract(p.x * p.y * p.z * (p.x + p.y + p.z)); }
float vnoise(vec3 p) {
  vec3 i = floor(p), f = fract(p); f = f * f * (3.0 - 2.0 * f);
  return mix(mix(mix(h31(i), h31(i + vec3(1, 0, 0)), f.x), mix(h31(i + vec3(0, 1, 0)), h31(i + vec3(1, 1, 0)), f.x), f.y),
             mix(mix(h31(i + vec3(0, 0, 1)), h31(i + vec3(1, 0, 1)), f.x), mix(h31(i + vec3(0, 1, 1)), h31(i + vec3(1, 1, 1)), f.x), f.y), f.z);
}

vec3 envMap(vec3 d, float lod) {
  vec3 c = mix(uGround, uSky, smoothstep(-0.35 - lod * 0.6, 0.35 + lod * 0.6, d.y));
  float b = 0.012 + lod * lod * 0.75;
  for (int i = 0; i < 3; i++) {
    float k = dot(d, uBoxDir[i].xyz);
    c += uBoxCol[i] * smoothstep(uBoxDir[i].w - b, uBoxDir[i].w + b * 0.35 + 0.004, k) * (1.0 - lod * 0.55);
  }
  return c;
}

float shadowTerm(vec3 wp, vec3 n) {
  vec4 lp = uLVP * vec4(wp + n * uShP.z, 1.0);
  vec3 q = lp.xyz * 0.5 + 0.5;
  if (q.z >= 1.0 || q.x < 0.0 || q.x > 1.0 || q.y < 0.0 || q.y > 1.0) return 1.0;
  float ang = ign(gl_FragCoord.xy) * 6.2831853, s = 0.0;
  for (int i = 0; i < 16; i++) {
    float fi = float(i), r = sqrt((fi + 0.5) / 16.0), a = fi * 2.39996323 + ang;
    s += texture(uShadow, vec3(q.xy + vec2(cos(a), sin(a)) * r * uShP.y * uShP.x, q.z - uShP.w));
  }
  return s / 16.0;
}

vec3 brdf(vec3 N, vec3 V, vec3 L, float a, vec3 F0, vec3 diff, float NoV) {
  float NoL = max(dot(N, L), 0.0);
  if (NoL <= 0.0) return vec3(0.0);
  vec3 H = normalize(V + L);
  float NoH = max(dot(N, H), 0.0), VoH = max(dot(V, H), 0.0), a2 = a * a;
  float dd = NoH * NoH * (a2 - 1.0) + 1.0, D = a2 / (3.14159265 * dd * dd);
  float k = a * 0.5, G = (NoL / (NoL * (1.0 - k) + k)) * (NoV / (NoV * (1.0 - k) + k));
  vec3 F = F0 + (1.0 - F0) * pow(1.0 - VoH, 5.0);
  return (diff / 3.14159265 + D * G * F / max(4.0 * NoL * NoV, 1e-3)) * NoL;
}

void main() {
  vec3 N = normalize(vN);
  float layer = vMat.w; vec2 uv = vUv;
  if (!gl_FrontFacing) {
    N = -N;
    if (vMisc.w > 0.5) { layer = vMisc.z; uv = vec2(vUv.x, vUvr.y - vUv0.y * vUvr.w); }
  }
  vec3 albedo = vCol.rgb; float alpha = vCol.a;
  if (layer >= 0.0) { vec4 t = texture(uTex, vec3(uv, layer)); albedo *= t.rgb; alpha *= t.a; }
  if (uCut > 0.5 && alpha < 0.5) discard;
  float rough = clamp(vMat.x, 0.045, 1.0), metal = vMat.y;
  if (vMisc.x > 0.0) {
    float g = vnoise(vW * 26.0) - 0.5, g2 = vnoise(vW * 61.0 + 7.0) - 0.5;
    N = normalize(N + (vec3(g, g2, g - g2)) * vMisc.x);
    rough = clamp(rough + g2 * vMisc.x * 0.8, 0.045, 1.0);
  }
  vec3 V = normalize(uCam - vW);
  float NoV = max(dot(N, V), 1e-3), a = rough * rough;
  vec3 F0 = mix(vec3(0.04), albedo, metal), diff = albedo * (1.0 - metal);
  float sh = shadowTerm(vW, N);
  vec3 col = brdf(N, V, uKeyDir, a, F0, diff, NoV) * uKeyCol * sh;
  col += brdf(N, V, uFillDir, a, F0, diff, NoV) * uFillCol;
  for (int i = 0; i < 8; i++) {
    if (i >= uPtN) break;
    vec3 L = uPtPos[i].xyz - vW; float d2 = dot(L, L); L *= inversesqrt(d2);
    float att = 1.0 / (1.0 + d2 * uPtPos[i].w);
    if (uPtDir[i].w > -1.0) att *= smoothstep(uPtDir[i].w, mix(uPtDir[i].w, 1.0, 0.45), dot(-L, uPtDir[i].xyz));
    col += brdf(N, V, L, a, F0, diff, NoV) * uPtCol[i].rgb * att;
  }
  vec3 R = reflect(-V, N);
  vec4 c0 = vec4(-1.0, -0.0275, -0.572, 0.022), c1 = vec4(1.0, 0.0425, 1.04, -0.04);
  vec4 rr = rough * c0 + c1;
  float a004 = min(rr.x * rr.x, exp2(-9.28 * NoV)) * rr.x + rr.y;
  vec2 ab = vec2(-1.04, 1.04) * a004 + rr.zw;
  vec3 amb = envMap(N, 1.0) * diff + envMap(R, rough) * (F0 * ab.x + ab.y);
  col += amb * uAmb * mix(uShP.x > 0.0 ? 0.62 : 1.0, 1.0, sh);
  col += albedo * vMat.z;
  float dist = length(uCam - vW);
  float fog = 1.0 - exp(-max(dist - uFogP.y, 0.0) * uFogP.x);
  col = mix(col, uFogCol, clamp(fog, 0.0, 1.0) * (1.0 - min(vMat.z, 1.0) * uFogP.z));
  o = vec4(col, alpha);
}`;

const VS_FS = `#version 300 es
out vec2 vUv;
void main() { vUv = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2)); gl_Position = vec4(vUv * 2.0 - 1.0, 0.0, 1.0); }`;

const FS_BG = `#version 300 es
precision highp float;
in vec2 vUv; uniform vec3 uTop, uBot, uGlow; uniform vec4 uGlowP; out vec4 o;
void main() {
  vec3 c = mix(uBot, uTop, smoothstep(0.0, 1.0, vUv.y));
  vec2 d = (vUv - uGlowP.xy) * vec2(uGlowP.w, 1.0);
  c += uGlow * exp(-dot(d, d) / (uGlowP.z * uGlowP.z));
  o = vec4(c, 1.0);
}`;

const FS_DOF = `#version 300 es
precision highp float;
in vec2 vUv; uniform sampler2D uColor, uDepth; uniform vec2 uPx, uNF; uniform vec4 uDof; out vec4 o;
float lin(float d) { float z = d * 2.0 - 1.0; return 2.0 * uNF.x * uNF.y / (uNF.y + uNF.x - z * (uNF.y - uNF.x)); }
float coc(float l) { return clamp((l - uDof.x) / l * uDof.y, -uDof.z, uDof.z); }
void main() {
  float cd = lin(texture(uDepth, vUv).r), cs = abs(coc(cd));
  vec3 col = texture(uColor, vUv).rgb; float tot = 1.0, radius = uDof.w;
  for (float ang = 0.0; radius < uDof.z; ang += 2.39996323) {
    vec2 tc = vUv + vec2(cos(ang), sin(ang)) * uPx * radius;
    vec3 sc = texture(uColor, tc).rgb; float sd = lin(texture(uDepth, tc).r), ss = abs(coc(sd));
    if (sd > cd) ss = clamp(ss, 0.0, cs * 2.0);
    float m = smoothstep(radius - 0.5, radius + 0.5, ss);
    col += mix(col / tot, sc, m); tot += 1.0;
    radius += uDof.w / radius;
  }
  o = vec4(col / tot, 1.0);
}`;

const FS_DOWN = `#version 300 es
precision highp float;
in vec2 vUv; uniform sampler2D uT; uniform vec2 uPx; uniform float uThr; out vec4 o;
vec3 pick(vec2 uv) {
  vec3 c = texture(uT, uv).rgb;
  if (uThr > 0.0) { float b = max(max(c.r, c.g), c.b); c *= max(b - uThr, 0.0) / max(b, 1e-4); c = min(c, vec3(24.0)); }
  return c;
}
void main() {
  vec3 c = pick(vUv) * 4.0;
  c += pick(vUv + uPx * vec2(-1, -1)) + pick(vUv + uPx * vec2(1, -1)) + pick(vUv + uPx * vec2(-1, 1)) + pick(vUv + uPx * vec2(1, 1));
  o = vec4(c / 8.0, 1.0);
}`;

const FS_UP = `#version 300 es
precision highp float;
in vec2 vUv; uniform sampler2D uT; uniform vec2 uPx; out vec4 o;
void main() {
  vec3 c = texture(uT, vUv + uPx * vec2(-2, 0)).rgb + texture(uT, vUv + uPx * vec2(2, 0)).rgb
         + texture(uT, vUv + uPx * vec2(0, -2)).rgb + texture(uT, vUv + uPx * vec2(0, 2)).rgb;
  c += 2.0 * (texture(uT, vUv + uPx * vec2(-1, -1)).rgb + texture(uT, vUv + uPx * vec2(1, -1)).rgb
            + texture(uT, vUv + uPx * vec2(-1, 1)).rgb + texture(uT, vUv + uPx * vec2(1, 1)).rgb);
  o = vec4(c / 12.0, 1.0);
}`;

const FS_OUT = `#version 300 es
precision highp float;
in vec2 vUv; uniform sampler2D uScene, uBloom; uniform vec4 uP; uniform vec4 uQ; out vec4 o;
float hash(vec2 p) { vec3 q = fract(vec3(p.xyx) * 0.1031); q += dot(q, q.yzx + 33.33); return fract((q.x + q.y) * q.z); }
void main() {
  vec2 d = vUv - 0.5;
  vec2 ca = d * dot(d, d) * uQ.y;
  vec3 c = vec3(texture(uScene, vUv + ca).r, texture(uScene, vUv).g, texture(uScene, vUv - ca).b);
  c += texture(uBloom, vUv).rgb * uP.y;
  c *= uP.x;
  c *= 1.0 - uP.z * smoothstep(0.25, 0.95, length(d * vec2(1.0, 0.85)) * 1.35);
  c = (c * (2.51 * c + 0.03)) / (c * (2.43 * c + 0.59) + 0.14);
  c = pow(clamp(c, 0.0, 1.0), vec3(1.0 / 2.2));
  c += (hash(gl_FragCoord.xy + uQ.x) - 0.5) * uP.w;
  o = vec4(c, 1.0);
}`;

/* ---------------------------------------------------------------- engine */
const STRIDE = 32;
let uid = 1;

function Engine(canvas, opts) {
  opts = opts || {};
  const gl = canvas.getContext('webgl2', { antialias: false, alpha: false, powerPreference: 'high-performance', preserveDrawingBuffer: !!opts.preserve });
  if (!gl) throw new Error('WebGL2 unavailable');
  this.gl = gl; this.canvas = canvas;
  this.float = !!gl.getExtension('EXT_color_buffer_float');
  gl.getExtension('OES_texture_float_linear');
  this.aniso = gl.getExtension('EXT_texture_filter_anisotropic');
  this.samples = Math.min(opts.samples || 4, gl.getParameter(gl.MAX_SAMPLES));
  this.shadowSize = opts.shadowSize || 4096;
  this.scale = opts.scale || 1; this.dead = false;
  this.root = new Node();
  this.batches = []; this.batchMap = new Map(); this.geoCache = new Map();
  this.cam = { eye: [0, 10, 40], target: [0, 0, 0], up: [0, 1, 0], fov: 30, near: 1, far: 600 };
  this.env = {
    key: { dir: [0.4, 0.8, 0.45], color: [1, 1, 1], power: 3 },
    fill: { dir: [-0.6, 0.3, 0.6], color: [1, 1, 1], power: 0.4 },
    sky: [0.5, 0.5, 0.5], ground: [0.1, 0.1, 0.1], amb: 1,
    boxes: [], points: [],
    fog: { color: [0, 0, 0], density: 0, start: 0, emisCut: 0.8 },
    bg: { top: [0, 0, 0], bottom: [0, 0, 0], glow: [0, 0, 0], gx: 0.5, gy: 0.5, gr: 0.4, ga: 1 },
    shadow: { center: [0, 0, 0], radius: 40, depth: 200, soft: 2.2, bias: 0.05, zbias: 0.0012 },
  };
  this.post = { exposure: 1, bloom: 0.5, threshold: 1.1, vignette: 0.35, grain: 0.02, ca: 0.0,
    dof: { on: false, focus: 40, aperture: 8, maxBlur: 12, step: 0.9 } };
  this.time = 0;
  this._init();
}

Engine.prototype._prog = function (vs, fs) {
  const gl = this.gl, p = gl.createProgram();
  for (const [type, src] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
    const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error('shader: ' + gl.getShaderInfoLog(s));
    gl.attachShader(p, s);
  }
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error('link: ' + gl.getProgramInfoLog(p));
  const u = {}, n = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS);
  for (let i = 0; i < n; i++) {
    const info = gl.getActiveUniform(p, i), name = info.name.replace(/\[0\]$/, '');
    u[name] = gl.getUniformLocation(p, info.name);
  }
  return { p, u };
};

Engine.prototype._init = function () {
  const gl = this.gl;
  this.pMain = this._prog(VS, FS); this.pShadow = this._prog(VS, FS_SHADOW);
  this.pBg = this._prog(VS_FS, FS_BG); this.pDof = this._prog(VS_FS, FS_DOF);
  this.pDown = this._prog(VS_FS, FS_DOWN); this.pUp = this._prog(VS_FS, FS_UP); this.pOut = this._prog(VS_FS, FS_OUT);
  this.fsVao = gl.createVertexArray();
  /* shadow map */
  const S = this.shadowSize;
  this.shadowTex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, this.shadowTex);
  gl.texStorage2D(gl.TEXTURE_2D, 1, gl.DEPTH_COMPONENT24, S, S);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_COMPARE_MODE, gl.COMPARE_REF_TO_TEXTURE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_COMPARE_FUNC, gl.LEQUAL);
  this.shadowFbo = gl.createFramebuffer();
  gl.bindFramebuffer(gl.FRAMEBUFFER, this.shadowFbo);
  gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.TEXTURE_2D, this.shadowTex, 0);
  gl.drawBuffers([gl.NONE]); gl.readBuffer(gl.NONE);
  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  /* 1x1 dummy array texture so samplers are always complete */
  this.dummy = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D_ARRAY, this.dummy);
  gl.texStorage3D(gl.TEXTURE_2D_ARRAY, 1, gl.RGBA8, 1, 1, 1);
  gl.texSubImage3D(gl.TEXTURE_2D_ARRAY, 0, 0, 0, 0, 1, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([255, 255, 255, 255]));
  this.view = m4(); this.proj = m4(); this.vp = m4(); this.lvp = m4();
  this.w = 0; this.h = 0;
};

Engine.prototype._target = function (w, h, depth) {
  const gl = this.gl, t = { w, h, fbo: gl.createFramebuffer(), tex: gl.createTexture() };
  gl.bindTexture(gl.TEXTURE_2D, t.tex);
  gl.texStorage2D(gl.TEXTURE_2D, 1, this.float ? gl.RGBA16F : gl.RGBA8, w, h);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  gl.bindFramebuffer(gl.FRAMEBUFFER, t.fbo);
  gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, t.tex, 0);
  if (depth) {
    t.depth = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, t.depth);
    gl.texStorage2D(gl.TEXTURE_2D, 1, gl.DEPTH_COMPONENT24, w, h);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.TEXTURE_2D, t.depth, 0);
  }
  return t;
};

Engine.prototype._freeTarget = function (t) {
  if (!t) return; const gl = this.gl;
  gl.deleteFramebuffer(t.fbo); gl.deleteTexture(t.tex); if (t.depth) gl.deleteTexture(t.depth);
};

Engine.prototype.resize = function () {
  const gl = this.gl, c = this.canvas, dpr = Math.min(global.devicePixelRatio || 1, 2) * this.scale;
  const w = Math.max(2, Math.round(c.clientWidth * dpr)), h = Math.max(2, Math.round(c.clientHeight * dpr));
  if (w === this.w && h === this.h) return;
  this.w = c.width = w; this.h = c.height = h; this.dpr = dpr;
  if (this.ms) { gl.deleteFramebuffer(this.ms.fbo); gl.deleteRenderbuffer(this.ms.color); gl.deleteRenderbuffer(this.ms.depth); }
  this.ms = { fbo: gl.createFramebuffer(), color: gl.createRenderbuffer(), depth: gl.createRenderbuffer() };
  gl.bindFramebuffer(gl.FRAMEBUFFER, this.ms.fbo);
  gl.bindRenderbuffer(gl.RENDERBUFFER, this.ms.color);
  gl.renderbufferStorageMultisample(gl.RENDERBUFFER, this.samples, this.float ? gl.RGBA16F : gl.RGBA8, w, h);
  gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.RENDERBUFFER, this.ms.color);
  gl.bindRenderbuffer(gl.RENDERBUFFER, this.ms.depth);
  gl.renderbufferStorageMultisample(gl.RENDERBUFFER, this.samples, gl.DEPTH_COMPONENT24, w, h);
  gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.RENDERBUFFER, this.ms.depth);
  this._freeTarget(this.scene); this._freeTarget(this.dofT);
  this.scene = this._target(w, h, true); this.dofT = this._target(w, h, false);
  (this.mips || []).forEach((t) => this._freeTarget(t));
  this.mips = [];
  let mw = w, mh = h;
  for (let i = 0; i < 6; i++) { mw = Math.max(2, mw >> 1); mh = Math.max(2, mh >> 1); this.mips.push(this._target(mw, mh, false)); }
  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
};

/* geometry cache */
Engine.prototype._geo = function (key, make) {
  let g = this.geoCache.get(key);
  if (g) return g;
  const gl = this.gl, d = make();
  g = { id: uid++, count: d.idx.length, vbo: gl.createBuffer(), ibo: gl.createBuffer() };
  gl.bindVertexArray(null);
  gl.bindBuffer(gl.ARRAY_BUFFER, g.vbo); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(d.v), gl.STATIC_DRAW);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, g.ibo); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint32Array(d.idx), gl.STATIC_DRAW);
  this.geoCache.set(key, g);
  return g;
};
Engine.prototype.rbox = function (w, h, d, r, k) { return this._geo(['b', w, h, d, r || 0, k == null ? 3 : k].join(), () => rboxData(w, h, d, r, k)); };
Engine.prototype.lathe = function (pts, seg) { return this._geo('l' + JSON.stringify(pts) + (seg || 40), () => latheData(pts, seg)); };
Engine.prototype.cyl = function (r, h, bevel, seg) {
  const b = bevel || 0, pts = [[0, 0], [r, 0]];
  if (b > 0) { for (let i = 0; i <= 5; i++) { const t = i / 5 * Math.PI / 2; pts.push([r - b + Math.sin(Math.PI / 2 - t) * b, h - b + Math.sin(t) * b]); } }
  else pts.push([r, h]);
  pts.push([0, h]);
  return this.lathe(pts, seg || 40);
};
Engine.prototype.sphere = function (r, seg) {
  const pts = []; for (let i = 0; i <= 16; i++) { const t = -Math.PI / 2 + i / 16 * Math.PI; pts.push([Math.cos(t) * r, Math.sin(t) * r]); }
  return this.lathe(pts, seg || 32);
};
Engine.prototype.plane = function (w, h, sy, fromBottom) { return this._geo(['p', w, h, sy || 1, fromBottom ? 1 : 0].join(), () => planeData(w, h, sy, fromBottom)); };

/* texture arrays painted from a 2D canvas */
Engine.prototype.texArray = function (w, h, n, o) {
  o = o || {};
  const gl = this.gl, tex = gl.createTexture(), levels = Math.floor(Math.log2(Math.max(w, h))) + 1;
  gl.bindTexture(gl.TEXTURE_2D_ARRAY, tex);
  gl.texStorage3D(gl.TEXTURE_2D_ARRAY, levels, gl.SRGB8_ALPHA8, w, h, n);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_S, o.repeat ? gl.REPEAT : gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_T, o.repeat ? gl.REPEAT : gl.CLAMP_TO_EDGE);
  if (this.aniso) gl.texParameterf(gl.TEXTURE_2D_ARRAY, this.aniso.TEXTURE_MAX_ANISOTROPY_EXT, Math.min(16, gl.getParameter(this.aniso.MAX_TEXTURE_MAX_ANISOTROPY_EXT)));
  const cv = document.createElement('canvas'); cv.width = w; cv.height = h;
  const ctx = cv.getContext('2d', { willReadFrequently: false });
  const t = { id: uid++, tex, w, h, n, ctx,
    draw: (i, fn) => {
      ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.clearRect(0, 0, w, h); ctx.save(); fn(ctx, w, h); ctx.restore();
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, tex);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
      gl.texSubImage3D(gl.TEXTURE_2D_ARRAY, 0, 0, 0, i, w, h, 1, gl.RGBA, gl.UNSIGNED_BYTE, cv);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      t.stale = true;
    },
    mip: () => { gl.bindTexture(gl.TEXTURE_2D_ARRAY, tex); gl.generateMipmap(gl.TEXTURE_2D_ARRAY); t.stale = false; } };
  return t;
};

/* ---- scene graph ---- */
function Node() {
  this.p = [0, 0, 0]; this.r = [0, 0, 0]; this.s = [1, 1, 1];
  this.local = m4(); this.world = m4(); this.kids = []; this.parent = null; this.dirty = true; this.inst = null; this.hidden = false;
}
Node.prototype.add = function (c) { c.parent = this; this.kids.push(c); c.dirty = true; return c; };
Node.prototype.pos = function (x, y, z) { this.p[0] = x; this.p[1] = y; this.p[2] = z; this.dirty = true; return this; };
Node.prototype.rot = function (x, y, z) { this.r[0] = x; this.r[1] = y; this.r[2] = z; this.dirty = true; return this; };
Node.prototype.scl = function (x, y, z) { this.s[0] = x; this.s[1] = y == null ? x : y; this.s[2] = z == null ? x : z; this.dirty = true; return this; };
Node.prototype.hide = function (h) { if (this.hidden !== !!h) { this.hidden = !!h; this.dirty = true; } return this; };
Node.prototype.update = function (force, hiddenUp) {
  const hid = hiddenUp || this.hidden;
  if (this.dirty || force) {
    compose(this.local, this.p, this.r, this.s);
    if (this.parent) mul(this.world, this.parent.world, this.local); else this.world.set(this.local);
    this.dirty = false; force = true;
    if (this.inst) this.inst.write(hid);
  } else if (this.inst && this.inst.dirty) this.inst.write(hid);
  for (let i = 0; i < this.kids.length; i++) this.kids[i].update(force, hid);
};

function Inst(batch, node, m) {
  this.batch = batch; this.node = node; this.i = batch.alloc(); this.dirty = true;
  this.color = srgb(m.color == null ? '#888888' : m.color); this.alpha = m.alpha == null ? 1 : m.alpha;
  this.rough = m.rough == null ? 0.5 : m.rough; this.metal = m.metal || 0; this.emis = m.emis || 0;
  this.layer = m.layer == null ? -1 : m.layer; this.uv = m.uv || [0, 0, 1, 1];
  this.grain = m.grain || 0; this.bend = m.bend || 0; this.back = m.back == null ? -1 : m.back;
}
Inst.prototype.set = function (k, v) { this[k] = k === 'color' ? srgb(v) : v; this.dirty = true; return this; };
Inst.prototype.write = function (hidden) {
  const d = this.batch.data, o = this.i * STRIDE;
  if (hidden) d.fill(0, o, o + 16); else d.set(this.node.world, o);
  d[o + 16] = this.color[0]; d[o + 17] = this.color[1]; d[o + 18] = this.color[2]; d[o + 19] = this.alpha;
  d[o + 20] = this.rough; d[o + 21] = this.metal; d[o + 22] = this.emis; d[o + 23] = this.layer;
  d[o + 24] = this.uv[0]; d[o + 25] = this.uv[1]; d[o + 26] = this.uv[2]; d[o + 27] = this.uv[3];
  d[o + 28] = this.grain; d[o + 29] = this.bend; d[o + 30] = this.back; d[o + 31] = this.back >= 0 ? 1 : 0;
  this.dirty = false; this.batch.dirty = true;
};

function Batch(eng, geo, o) {
  const gl = eng.gl;
  this.eng = eng; this.geo = geo; this.o = o; this.cap = 16; this.n = 0;
  this.data = new Float32Array(this.cap * STRIDE); this.dirty = true; this.grown = true;
  this.vao = gl.createVertexArray(); this.buf = gl.createBuffer();
  gl.bindVertexArray(this.vao);
  gl.bindBuffer(gl.ARRAY_BUFFER, geo.vbo);
  gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 32, 0);
  gl.enableVertexAttribArray(1); gl.vertexAttribPointer(1, 3, gl.FLOAT, false, 32, 12);
  gl.enableVertexAttribArray(2); gl.vertexAttribPointer(2, 2, gl.FLOAT, false, 32, 24);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, geo.ibo);
  gl.bindBuffer(gl.ARRAY_BUFFER, this.buf);
  for (let i = 0; i < 8; i++) {
    gl.enableVertexAttribArray(3 + i); gl.vertexAttribPointer(3 + i, 4, gl.FLOAT, false, STRIDE * 4, i * 16);
    gl.vertexAttribDivisor(3 + i, 1);
  }
  gl.bindVertexArray(null);
}
Batch.prototype.alloc = function () {
  if (this.n === this.cap) { this.cap *= 2; const d = new Float32Array(this.cap * STRIDE); d.set(this.data); this.data = d; this.grown = true; }
  this.dirty = true; return this.n++;
};
Batch.prototype.upload = function () {
  const gl = this.eng.gl;
  gl.bindBuffer(gl.ARRAY_BUFFER, this.buf);
  if (this.grown) { gl.bufferData(gl.ARRAY_BUFFER, this.data, gl.DYNAMIC_DRAW); this.grown = false; }
  else gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.data, 0, this.n * STRIDE);
  this.dirty = false;
};

Engine.prototype.group = function (parent) { return (parent || this.root).add(new Node()); };

/* material: color rough metal emis alpha layer uv grain bend back | tex blend('opaque'|'cut'|'blend') double cast */
Engine.prototype.mesh = function (geo, m, parent) {
  m = m || {};
  const blend = m.blend || 'opaque', key = [geo.id, m.tex ? m.tex.id : 0, blend, m.double ? 1 : 0, m.cast === false ? 0 : 1].join('|');
  let b = this.batchMap.get(key);
  if (!b) {
    b = new Batch(this, geo, { tex: m.tex || null, blend, double: !!m.double, cast: m.cast !== false && blend !== 'blend' });
    this.batchMap.set(key, b); this.batches.push(b);
  }
  const node = (parent || this.root).add(new Node());
  node.inst = new Inst(b, node, m);
  return node;
};

Engine.prototype._draw = function (prog, shadowPass) {
  const gl = this.gl;
  for (let pass = 0; pass < 2; pass++) {
    for (const b of this.batches) {
      const blended = b.o.blend === 'blend';
      if ((pass === 1) !== blended || !b.n) continue;
      if (shadowPass && (!b.o.cast || blended)) continue;
      if (b.o.double) gl.disable(gl.CULL_FACE); else gl.enable(gl.CULL_FACE);
      if (blended) { gl.enable(gl.BLEND); gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ZERO, gl.ONE); gl.depthMask(false); }
      else { gl.disable(gl.BLEND); gl.depthMask(true); }
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, b.o.tex ? b.o.tex.tex : this.dummy);
      gl.uniform1f(prog.u.uCut, b.o.blend === 'cut' ? 1 : 0);
      gl.bindVertexArray(b.vao);
      gl.drawElementsInstanced(gl.TRIANGLES, b.geo.count, gl.UNSIGNED_INT, 0, b.n);
    }
  }
  gl.depthMask(true); gl.disable(gl.BLEND); gl.bindVertexArray(null);
};

Engine.prototype._fs = function () { const gl = this.gl; gl.bindVertexArray(this.fsVao); gl.drawArrays(gl.TRIANGLES, 0, 3); };

Engine.prototype.render = function () {
  const gl = this.gl, env = this.env, cam = this.cam, post = this.post;
  this.resize();
  this.root.update(false, false);
  for (const b of this.batches) if (b.dirty) b.upload();
  for (const b of this.batches) if (b.o.tex && b.o.tex.stale) b.o.tex.mip();
  gl.bindBuffer(gl.ARRAY_BUFFER, null);

  perspective(this.proj, cam.fov * Math.PI / 180, this.w / this.h, cam.near, cam.far);
  lookAt(this.view, cam.eye, cam.target, cam.up);
  mul(this.vp, this.proj, this.view);
  const kd = norm3(env.key.dir), sh = env.shadow, lv = m4(), lp = m4();
  const le = [sh.center[0] + kd[0] * sh.depth * 0.5, sh.center[1] + kd[1] * sh.depth * 0.5, sh.center[2] + kd[2] * sh.depth * 0.5];
  lookAt(lv, le, sh.center, Math.abs(kd[1]) > 0.98 ? [0, 0, -1] : [0, 1, 0]);
  ortho(lp, -sh.radius, sh.radius, -sh.radius, sh.radius, 0.1, sh.depth);
  mul(this.lvp, lp, lv);

  gl.enable(gl.DEPTH_TEST); gl.depthFunc(gl.LEQUAL); gl.cullFace(gl.BACK);

  /* shadow pass */
  gl.bindFramebuffer(gl.FRAMEBUFFER, this.shadowFbo);
  gl.viewport(0, 0, this.shadowSize, this.shadowSize);
  gl.clear(gl.DEPTH_BUFFER_BIT);
  gl.useProgram(this.pShadow.p);
  gl.uniformMatrix4fv(this.pShadow.u.uVP, false, this.lvp);
  gl.uniform1i(this.pShadow.u.uTex, 0);
  gl.enable(gl.POLYGON_OFFSET_FILL); gl.polygonOffset(1.5, 2.0);
  this._draw(this.pShadow, true);
  gl.disable(gl.POLYGON_OFFSET_FILL);

  /* main pass */
  gl.bindFramebuffer(gl.FRAMEBUFFER, this.ms.fbo);
  gl.viewport(0, 0, this.w, this.h);
  gl.clearColor(0, 0, 0, 1); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
  gl.disable(gl.DEPTH_TEST); gl.depthMask(false);
  gl.useProgram(this.pBg.p);
  gl.uniform3fv(this.pBg.u.uTop, env.bg.top); gl.uniform3fv(this.pBg.u.uBot, env.bg.bottom); gl.uniform3fv(this.pBg.u.uGlow, env.bg.glow);
  gl.uniform4f(this.pBg.u.uGlowP, env.bg.gx, env.bg.gy, env.bg.gr, env.bg.ga * this.w / this.h);
  this._fs();
  gl.enable(gl.DEPTH_TEST); gl.depthMask(true);

  const P = this.pMain, u = P.u;
  gl.useProgram(P.p);
  gl.uniformMatrix4fv(u.uVP, false, this.vp); gl.uniformMatrix4fv(u.uLVP, false, this.lvp);
  gl.uniform3fv(u.uCam, cam.eye);
  gl.uniform3fv(u.uKeyDir, kd); gl.uniform3fv(u.uKeyCol, env.key.color.map((c) => c * env.key.power));
  gl.uniform3fv(u.uFillDir, norm3(env.fill.dir)); gl.uniform3fv(u.uFillCol, env.fill.color.map((c) => c * env.fill.power));
  gl.uniform3fv(u.uSky, env.sky); gl.uniform3fv(u.uGround, env.ground); gl.uniform1f(u.uAmb, env.amb);
  const bd = new Float32Array(12), bc = new Float32Array(9);
  for (let i = 0; i < 3; i++) {
    const b = env.boxes[i];
    if (!b) { bd[i * 4 + 1] = 1; bd[i * 4 + 3] = 2; continue; }
    const d = norm3(b.dir); bd.set(d, i * 4); bd[i * 4 + 3] = Math.cos(b.size * Math.PI / 180);
    bc[i * 3] = b.color[0] * b.power; bc[i * 3 + 1] = b.color[1] * b.power; bc[i * 3 + 2] = b.color[2] * b.power;
  }
  gl.uniform4fv(u.uBoxDir, bd); gl.uniform3fv(u.uBoxCol, bc);
  const n = Math.min(env.points.length, 8), pp = new Float32Array(32), pc = new Float32Array(32), pd = new Float32Array(32);
  for (let i = 0; i < n; i++) {
    const p = env.points[i];
    pp.set(p.pos, i * 4); pp[i * 4 + 3] = 1 / ((p.radius || 10) * (p.radius || 10));
    pc[i * 4] = p.color[0] * p.power; pc[i * 4 + 1] = p.color[1] * p.power; pc[i * 4 + 2] = p.color[2] * p.power;
    if (p.dir) { pd.set(norm3(p.dir), i * 4); pd[i * 4 + 3] = Math.cos((p.cone || 30) * Math.PI / 180); } else pd[i * 4 + 3] = -2;
  }
  gl.uniform4fv(u.uPtPos, pp); gl.uniform4fv(u.uPtCol, pc); gl.uniform4fv(u.uPtDir, pd); gl.uniform1i(u.uPtN, n);
  gl.uniform4f(u.uShP, 1 / this.shadowSize, sh.soft, sh.bias, sh.zbias);
  gl.uniform3fv(u.uFogCol, env.fog.color); gl.uniform3f(u.uFogP, env.fog.density, env.fog.start, env.fog.emisCut);
  gl.uniform1i(u.uTex, 0); gl.uniform1i(u.uShadow, 1);
  gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, this.shadowTex);
  this._draw(P, false);

  /* resolve */
  gl.bindFramebuffer(gl.READ_FRAMEBUFFER, this.ms.fbo); gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, this.scene.fbo);
  gl.blitFramebuffer(0, 0, this.w, this.h, 0, 0, this.w, this.h, gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT, gl.NEAREST);
  gl.disable(gl.DEPTH_TEST); gl.disable(gl.CULL_FACE);

  /* depth of field */
  let src = this.scene;
  if (post.dof.on) {
    gl.bindFramebuffer(gl.FRAMEBUFFER, this.dofT.fbo);
    gl.useProgram(this.pDof.p);
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, this.scene.tex);
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, this.scene.depth);
    gl.uniform1i(this.pDof.u.uColor, 0); gl.uniform1i(this.pDof.u.uDepth, 1);
    gl.uniform2f(this.pDof.u.uPx, 1 / this.w, 1 / this.h); gl.uniform2f(this.pDof.u.uNF, cam.near, cam.far);
    gl.uniform4f(this.pDof.u.uDof, post.dof.focus, post.dof.aperture * this.dpr, post.dof.maxBlur * this.dpr, post.dof.step);
    this._fs();
    src = this.dofT;
  }

  /* bloom */
  gl.useProgram(this.pDown.p); gl.uniform1i(this.pDown.u.uT, 0); gl.activeTexture(gl.TEXTURE0);
  let prev = src;
  for (let i = 0; i < this.mips.length; i++) {
    const t = this.mips[i];
    gl.bindFramebuffer(gl.FRAMEBUFFER, t.fbo); gl.viewport(0, 0, t.w, t.h);
    gl.bindTexture(gl.TEXTURE_2D, prev.tex);
    gl.uniform2f(this.pDown.u.uPx, 0.5 / t.w, 0.5 / t.h); gl.uniform1f(this.pDown.u.uThr, i === 0 ? post.threshold : 0);
    this._fs(); prev = t;
  }
  gl.useProgram(this.pUp.p); gl.uniform1i(this.pUp.u.uT, 0);
  gl.enable(gl.BLEND); gl.blendFunc(gl.ONE, gl.ONE);
  for (let i = this.mips.length - 1; i > 0; i--) {
    const t = this.mips[i - 1], s = this.mips[i];
    gl.bindFramebuffer(gl.FRAMEBUFFER, t.fbo); gl.viewport(0, 0, t.w, t.h);
    gl.bindTexture(gl.TEXTURE_2D, s.tex); gl.uniform2f(this.pUp.u.uPx, 0.5 / s.w, 0.5 / s.h);
    this._fs();
  }
  gl.disable(gl.BLEND);

  /* output */
  gl.bindFramebuffer(gl.FRAMEBUFFER, null); gl.viewport(0, 0, this.w, this.h);
  gl.useProgram(this.pOut.p);
  gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, src.tex);
  gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, this.mips[0].tex);
  gl.uniform1i(this.pOut.u.uScene, 0); gl.uniform1i(this.pOut.u.uBloom, 1);
  gl.uniform4f(this.pOut.u.uP, post.exposure, post.bloom / this.mips.length * 2.2, post.vignette, post.grain);
  gl.uniform4f(this.pOut.u.uQ, (this.time * 60 | 0) % 997, post.ca, 0, 0);
  this._fs();
  gl.activeTexture(gl.TEXTURE0);
};

Engine.prototype.run = function (tick) {
  let last = performance.now();
  const loop = (now) => {
    if (this.dead) return;
    const raw = (now - last) / 1000, dt = Math.min(0.05, raw); last = now; this.time += dt;
    try { tick(this.time, dt, raw); this.render(); } catch (e) { this.dead = true; if (this.onerror) this.onerror(e); else throw e; return; }
    this.raf = requestAnimationFrame(loop);
  };
  this.raf = requestAnimationFrame(loop);
};
/* stop drawing and give the GPU memory back */
Engine.prototype.stop = function () {
  this.dead = true; cancelAnimationFrame(this.raf);
  const ext = this.gl.getExtension('WEBGL_lose_context'); if (ext) ext.loseContext();
};

global.Hall = { Engine, srgb, util: { m4, mul, compose, norm3 } };
})(window);
