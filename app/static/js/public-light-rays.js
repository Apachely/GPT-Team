// Shared visual-only light rays from the redemption page.
window.initPublicLightRays = function initPublicLightRays(container) {
    if (!container) return;

    const canvas = document.createElement('canvas');
    canvas.setAttribute('aria-hidden', 'true');
    container.replaceChildren(canvas);
    const gl = canvas.getContext('webgl', { alpha: true, antialias: false });
    if (!gl) { canvas.remove(); return; }

    const vertexSource = `
        attribute vec2 position;
        varying vec2 vUv;
        void main() {
            vUv = position * 0.5 + 0.5;
            gl_Position = vec4(position, 0.0, 1.0);
        }
    `;
    const fragmentSource = `
        precision highp float;
        uniform float iTime;
        uniform vec2 iResolution;
        uniform vec2 mousePos;
        uniform float motionEnabled;
        varying vec2 vUv;

        float hash(vec2 p) {
            return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453);
        }

        float rayStrength(vec2 source, vec2 direction, vec2 point, float seed, float speed) {
            vec2 delta = point - source;
            float distanceToSource = length(delta);
            vec2 normalized = normalize(delta + vec2(0.0001));
            float angle = max(dot(normalized, direction), 0.0);
            float spread = pow(angle, 8.0);
            float lengthFade = clamp((iResolution.y * 1.45 - distanceToSource) / (iResolution.y * 1.45), 0.0, 1.0);
            float wave = 0.72 + 0.28 * sin(iTime * speed + seed + distanceToSource * 0.012);
            return spread * lengthFade * wave;
        }

        void main() {
            vec2 pixel = vec2(gl_FragCoord.x, iResolution.y - gl_FragCoord.y);
            vec2 source = vec2(iResolution.x * 0.52, -iResolution.y * 0.18);
            vec2 mouse = mousePos * iResolution;
            vec2 direction = normalize(mix(vec2(0.0, 1.0), normalize(mouse - source), 0.10));
            float rays = rayStrength(source, direction, pixel, 1.7, 0.65);
            rays += rayStrength(source + vec2(70.0, 0.0), direction, pixel, 3.2, 0.42) * 0.72;
            rays += rayStrength(source - vec2(90.0, 0.0), direction, pixel, 5.8, 0.31) * 0.58;
            float grain = (hash(pixel * 0.035 + iTime * 0.02) - 0.5) * 0.025;
            float brightness = 0.35 + 0.65 * (1.0 - pixel.y / max(iResolution.y, 1.0));
            vec3 color = vec3(0.34, 0.62, 1.0) * rays * brightness;
            color += vec3(0.08, 0.25, 0.34) * rays * 0.55;
            color += grain;
            float alpha = clamp(rays * 0.52, 0.0, 0.42);
            gl_FragColor = vec4(max(color, vec3(0.0)), alpha);
        }
    `;

    const compile = (type, source) => {
        const shader = gl.createShader(type);
        gl.shaderSource(shader, source);
        gl.compileShader(shader);
        if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
            const error = gl.getShaderInfoLog(shader);
            gl.deleteShader(shader);
            throw new Error(error || 'LightRays shader compile failed');
        }
        return shader;
    };

    let program;
    let buffer;
    let frameId = null;
    let resizeObserver = null;
    let disposed = false;
    try {
        const vertex = compile(gl.VERTEX_SHADER, vertexSource);
        const fragment = compile(gl.FRAGMENT_SHADER, fragmentSource);
        program = gl.createProgram();
        gl.attachShader(program, vertex);
        gl.attachShader(program, fragment);
        gl.linkProgram(program);
        gl.deleteShader(vertex);
        gl.deleteShader(fragment);
        if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error('LightRays program link failed');

        buffer = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
        gl.useProgram(program);
        const position = gl.getAttribLocation(program, 'position');
        gl.enableVertexAttribArray(position);
        gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0);

        const timeUniform = gl.getUniformLocation(program, 'iTime');
        const resolutionUniform = gl.getUniformLocation(program, 'iResolution');
        const mouseUniform = gl.getUniformLocation(program, 'mousePos');
        const motionUniform = gl.getUniformLocation(program, 'motionEnabled');
        const mouse = { x: 0.52, y: 0.45 };
        const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

        const resize = () => {
            const rect = container.getBoundingClientRect();
            const dpr = Math.min(window.devicePixelRatio || 1, 2);
            canvas.width = Math.max(1, Math.floor(rect.width * dpr));
            canvas.height = Math.max(1, Math.floor(rect.height * dpr));
            canvas.style.width = '100%';
            canvas.style.height = '100%';
            gl.viewport(0, 0, canvas.width, canvas.height);
            if (reduceMotion.matches && document.visibilityState === 'visible') {
                if (frameId) cancelAnimationFrame(frameId);
                frameId = requestAnimationFrame(draw);
            }
        };
        const draw = timestamp => {
            if (disposed) return;
            gl.useProgram(program);
            gl.uniform1f(timeUniform, reduceMotion.matches ? 0 : timestamp * 0.001);
            gl.uniform2f(resolutionUniform, canvas.width, canvas.height);
            gl.uniform2f(mouseUniform, mouse.x, mouse.y);
            gl.uniform1f(motionUniform, reduceMotion.matches ? 0 : 1);
            gl.enable(gl.BLEND);
            gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
            gl.clearColor(0, 0, 0, 0);
            gl.clear(gl.COLOR_BUFFER_BIT);
            gl.drawArrays(gl.TRIANGLES, 0, 3);
            if (!reduceMotion.matches && document.visibilityState === 'visible') frameId = requestAnimationFrame(draw);
        };
        const pointerMove = event => {
            const rect = container.getBoundingClientRect();
            mouse.x = Math.max(0, Math.min(1, (event.clientX - rect.left) / Math.max(rect.width, 1)));
            mouse.y = Math.max(0, Math.min(1, 1 - (event.clientY - rect.top) / Math.max(rect.height, 1)));
        };
        const visibilityChange = () => {
            if (frameId) cancelAnimationFrame(frameId);
            frameId = null;
            if (document.visibilityState === 'visible') frameId = requestAnimationFrame(draw);
        };
        resizeObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(resize) : null;
        resizeObserver?.observe(container);
        window.addEventListener('resize', resize);
        container.addEventListener('pointermove', pointerMove, { passive: true });
        document.addEventListener('visibilitychange', visibilityChange);
        document.addEventListener('public:tab-change', visibilityChange);
        reduceMotion.addEventListener('change', visibilityChange);
        resize();
        frameId = requestAnimationFrame(draw);
        return () => {
            disposed = true;
            if (frameId) cancelAnimationFrame(frameId);
            resizeObserver?.disconnect();
            window.removeEventListener('resize', resize);
            container.removeEventListener('pointermove', pointerMove);
            document.removeEventListener('visibilitychange', visibilityChange);
            document.removeEventListener('public:tab-change', visibilityChange);
            reduceMotion.removeEventListener('change', visibilityChange);
            if (program) gl.deleteProgram(program);
            if (buffer) gl.deleteBuffer(buffer);
            canvas.remove();
        };
    } catch (error) {
        console.warn('LightRays 初始化失败，使用 CSS 背景降级:', error);
        if (program) gl.deleteProgram(program);
        if (buffer) gl.deleteBuffer(buffer);
        canvas.remove();
    }
};
