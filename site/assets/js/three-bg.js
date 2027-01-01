/* 首屏动态背景：three.js 本地模块，无外部网络请求。
   底座六边形平台 + 14 个行业包立方体 + 三平台轨道环。
   reduced-motion 或无 WebGL 时连 three.js 都不下载 —— 入口按需动态 import。 */
const canvas = document.getElementById("base-canvas");
if (canvas && !lightweightMode() && webglOk()) {
  import("./three.module.min.js")
    .then(function (THREE) { init(canvas, THREE); })
    .catch(function () {});
}

function lightweightMode() {
  const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches
    || window.innerWidth < 768
    || (conn && conn.saveData === true);
}

function webglOk() {
  try {
    const probe = document.createElement("canvas");
    return !!(probe.getContext("webgl2") || probe.getContext("webgl"));
  } catch (err) {
    return false;
  }
}

function init(canvas, THREE) {
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({
      canvas,
      alpha: true,
      antialias: true,
      powerPreference: "high-performance"
    });
  } catch (err) {
    return;
  }

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 100);
  camera.position.set(0, 0, 15);

  const group = new THREE.Group();
  scene.add(group);

  const base = 0x2f6bff;
  const amber = 0xffb43b;
  const teal = 0x1d9b8a;
  const pale = 0xc7d8ff;
  const packColors = [
    0xf0a81e, 0xe85d8a, 0x2e8fa8, 0x2fa866, 0xf2c94c, 0xb4763f, 0x7d5be0,
    0x4f6fd8, 0x9c5bd6, 0xc75a6a, 0x3f9d7a, 0x8b6b3e, 0xd97a3f, 0x5a7ea8
  ];

  /* 底座平台：三层同心六边形线框 + 中央线框二十面体 */
  function hexPoints(radius) {
    const pts = [];
    for (let i = 0; i < 6; i++) {
      const a = Math.PI / 6 + (i * Math.PI) / 3;
      pts.push(new THREE.Vector3(Math.cos(a) * radius, Math.sin(a) * radius, 0));
    }
    return pts;
  }
  [1.15, 1.95, 2.8].forEach(function (r, i) {
    const geo = new THREE.BufferGeometry().setFromPoints(hexPoints(r));
    const mat = new THREE.LineBasicMaterial({
      color: i === 1 ? pale : base,
      transparent: true,
      opacity: 0.6 - i * 0.14
    });
    group.add(new THREE.LineLoop(geo, mat));
  });

  const core = new THREE.LineSegments(
    new THREE.EdgesGeometry(new THREE.IcosahedronGeometry(1.05, 0)),
    new THREE.LineBasicMaterial({ color: base, transparent: true, opacity: 0.85 })
  );
  group.add(core);

  /* 14 个行业包：环绕底座的线框立方体，颜色对应 14 个行业包 */
  const cubes = [];
  const linePositions = new Float32Array(packColors.length * 2 * 3);
  const lineColors = [];
  const ringRadius = 4.7;
  packColors.forEach(function (color, i) {
    const angle = (i / packColors.length) * Math.PI * 2 - Math.PI / 2;
    const x = Math.cos(angle) * ringRadius;
    const y = Math.sin(angle) * ringRadius;
    const z = Math.sin(angle * 2) * 0.6;
    const size = 0.62;
    const mesh = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.BoxGeometry(size, size, size)),
      new THREE.LineBasicMaterial({ color: color, transparent: true, opacity: 0.9 })
    );
    mesh.position.set(x, y, z);
    mesh.userData = { baseY: y, phase: i * 0.9, speed: 0.4 + (i % 3) * 0.15 };
    group.add(mesh);
    cubes.push(mesh);

    const o = i * 6;
    linePositions[o] = 0; linePositions[o + 1] = 0; linePositions[o + 2] = 0;
    linePositions[o + 3] = x * 0.55; linePositions[o + 4] = y * 0.55; linePositions[o + 5] = z * 0.55;
    const c = new THREE.Color(color);
    lineColors.push(c.r * 0.6, c.g * 0.6, c.b * 0.6, c.r * 0.6, c.g * 0.6, c.b * 0.6);
  });
  const linkGeo = new THREE.BufferGeometry();
  linkGeo.setAttribute("position", new THREE.BufferAttribute(linePositions, 3));
  linkGeo.setAttribute("color", new THREE.BufferAttribute(new Float32Array(lineColors), 3));
  const links = new THREE.LineSegments(linkGeo, new THREE.LineBasicMaterial({
    vertexColors: true, transparent: true, opacity: 0.35
  }));
  group.add(links);

  /* 三平台轨道环 */
  const rings = [];
  [6.4, 7.3, 8.2].forEach(function (radius, i) {
    const pts = [];
    for (let j = 0; j < 72; j++) {
      const a = (j / 72) * Math.PI * 2;
      pts.push(new THREE.Vector3(Math.cos(a) * radius, 0, Math.sin(a) * radius));
    }
    const geo = new THREE.BufferGeometry().setFromPoints(pts);
    const mat = new THREE.LineBasicMaterial({
      color: i === 0 ? base : i === 1 ? teal : amber,
      transparent: true,
      opacity: 0.26 - i * 0.045
    });
    const loop = new THREE.LineLoop(geo, mat);
    loop.rotation.x = 1.16 + i * 0.16;
    loop.rotation.z = i * 0.42;
    loop.userData = { speed: (i % 2 === 0 ? 1 : -1) * (0.025 + i * 0.008) };
    group.add(loop);
    rings.push(loop);
  });

  /* 细碎光点 */
  const count = window.innerWidth < 760 ? 70 : 130;
  const positions = new Float32Array(count * 3);
  for (let i = 0; i < count; i++) {
    positions[i * 3] = (Math.random() - 0.5) * 32;
    positions[i * 3 + 1] = (Math.random() - 0.5) * 18;
    positions[i * 3 + 2] = -7 + Math.random() * 8;
  }
  const pointGeo = new THREE.BufferGeometry();
  pointGeo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  const points = new THREE.Points(pointGeo, new THREE.PointsMaterial({
    color: pale, size: 0.055, transparent: true, opacity: 0.55, depthWrite: false
  }));
  group.add(points);

  group.rotation.set(-0.58, 0, -0.08);

  let pointerX = 0;
  let pointerY = 0;
  let targetX = 0;
  let targetY = 0;
  window.addEventListener("pointermove", function (e) {
    pointerX = e.clientX / window.innerWidth - 0.5;
    pointerY = e.clientY / window.innerHeight - 0.5;
  }, { passive: true });

  function resize() {
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(1, rect.width);
    const height = Math.max(1, rect.height);
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    if (reduceMotion) renderer.render(scene, camera);
  }
  resize();
  if ("ResizeObserver" in window) new ResizeObserver(resize).observe(canvas);
  else window.addEventListener("resize", resize);

  let visible = true;
  let raf = 0;

  function frame(now) {
    if (!visible || document.hidden) {
      raf = 0;
      return;
    }
    const t = now * 0.001;
    targetX += (pointerX - targetX) * 0.035;
    targetY += (pointerY - targetY) * 0.035;
    group.rotation.y = targetX * 0.24 + Math.sin(t * 0.12) * 0.06;
    group.rotation.x = -0.58 + targetY * 0.12;
    group.position.y = Math.sin(t * 0.24) * 0.16;
    core.rotation.y += 0.004;
    core.rotation.x = Math.sin(t * 0.3) * 0.15;
    cubes.forEach(function (mesh) {
      const u = mesh.userData;
      mesh.position.y = u.baseY + Math.sin(t * u.speed + u.phase) * 0.28;
      mesh.rotation.x += 0.003 + u.speed * 0.002;
      mesh.rotation.y += 0.005;
    });
    rings.forEach(function (ring) {
      ring.rotation.z += ring.userData.speed * 0.04;
    });
    points.rotation.y = Math.sin(t * 0.05) * 0.12;
    renderer.render(scene, camera);
    raf = requestAnimationFrame(frame);
  }

  function start() {
    if (!raf && !reduceMotion) raf = requestAnimationFrame(frame);
  }

  if ("IntersectionObserver" in window) {
    new IntersectionObserver(function (entries) {
      visible = entries[0].isIntersecting;
      if (visible) start();
    }).observe(canvas);
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) start();
  });

  if (reduceMotion) renderer.render(scene, camera);
  else start();
}
