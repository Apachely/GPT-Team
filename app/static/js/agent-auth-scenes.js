/* Reuse the classic scenes only on the public authentication pages. */
(() => {
    const hosts = document.querySelectorAll('[data-agent-auth-scene]');
    if (!hosts.length) return;
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');

    function tunnel(host) {
        const renderer = new THREE.WebGLRenderer({ alpha: false, antialias: false, powerPreference: 'low-power' });
        renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 1.5));
        host.appendChild(renderer.domElement);
        const scene = new THREE.Scene();
        const camera = new THREE.Camera();
        const uniforms = { iResolution: { value: new THREE.Vector2() }, iTime: { value: 0 }, uMouseOffset: { value: new THREE.Vector2() } };
        const material = new THREE.ShaderMaterial({
            uniforms,
            vertexShader: 'void main(){ gl_Position=vec4(position.xy,0.0,1.0); }',
            fragmentShader: `
                uniform vec2 iResolution; uniform float iTime; uniform vec2 uMouseOffset;
                void main(){
                    vec2 uv=(gl_FragCoord.xy-.5*iResolution)/min(iResolution.y,iResolution.x); uv-=uMouseOffset; uv/=2.0001;
                    float r=length(uv); float angle=atan(uv.y,uv.x); float depth=-log(r+.0001);
                    float swing=sin(iTime*.15)*.25; float waveOffset=sin(depth*1.2+iTime*-.1)*.045;
                    float finalAngle=fract((angle/6.2831853)+.5+waveOffset+swing); float cableID=floor(finalAngle*20.0); float gvX=fract(finalAngle*20.0)-.5;
                    float rand=fract(sin(cableID*12.9898)*43758.5453); float randSpeed=(.4+rand*.6)*-.8; float cableThick=.1725*(.6+rand*.4);
                    vec3 cableCol=vec3(.6588,.3333,.9686); cableCol*=1.0+(rand-.5)*.4;
                    float pulseFact=fract(depth+iTime*randSpeed); float distToCore=abs(gvX);
                    float rimGlow=1.0-smoothstep(0.0,.0325,abs(distToCore-cableThick));
                    float pulseMask=1.0-smoothstep(cableThick-.05,cableThick,distToCore);
                    float dataPulse=1.0-smoothstep(.0,.28,abs(pulseFact-.5));
                    vec3 fiberCol=cableCol*rimGlow*1.3+vec3(.6588,.3333,.9686)*dataPulse*3.0*pulseMask;
                    float distFade=smoothstep(0.0,.5,r)*(1.0-smoothstep(1.1,2.0,r));
                    float intensity=clamp(rimGlow+dataPulse*pulseMask,0.0,1.0)*distFade;
                    gl_FragColor=vec4(clamp(fiberCol*intensity,0.0,1.0),1.0);
                }`
        });
        scene.add(new THREE.Mesh(new THREE.PlaneGeometry(2, 2), material));
        const pointer = new THREE.Vector2();
        let raf = 0, running = false, last = 0;
        const resize = () => {
            renderer.setSize(Math.max(1, host.clientWidth), Math.max(1, host.clientHeight));
            renderer.getDrawingBufferSize(uniforms.iResolution.value);
            renderer.render(scene, camera);
        };
        const draw = (now) => {
            if (!running) return;
            if (now - last >= 1000 / 30 || reduced.matches) {
                uniforms.uMouseOffset.value.lerp(pointer, .1);
                uniforms.iTime.value = reduced.matches ? 0 : now / 1000;
                renderer.render(scene, camera);
                last = now;
            }
            if (!reduced.matches) raf = requestAnimationFrame(draw);
        };
        const start = () => { if (!running) { running = true; draw(performance.now()); } };
        const stop = () => { running = false; cancelAnimationFrame(raf); };
        window.addEventListener('pointermove', (e) => {
            const box = host.getBoundingClientRect();
            pointer.set((e.clientX / box.width - .5) * .2, -((e.clientY / box.height - .5) * .2));
        }, { passive: true });
        window.addEventListener('resize', resize, { passive: true });
        resize();
        return { start, stop };
    }

    for (const host of hosts) {
        let effect;
        try {
            effect = host.dataset.agentAuthScene === 'tunnel' ? tunnel(host) : window.initLiquidEther?.(host, {
                colors: ['#05030b', '#5a2188', '#b264d8'], autoIntensity: 1.55, mouseForce: 14,
                resolution: innerWidth < 600 ? .18 : .28, iterationsPoisson: 16
            });
        } catch (error) { console.warn('Auth background unavailable', error); }
        if (!effect) continue;
        const sync = () => {
            effect.stop();
            if (!document.hidden && !reduced.matches) effect.start();
        };
        document.addEventListener('visibilitychange', sync);
        reduced.addEventListener('change', sync);
        window.addEventListener('pagehide', () => effect.stop());
        window.addEventListener('pageshow', sync);
        sync();
    }
    window.lucide?.createIcons();
})();
