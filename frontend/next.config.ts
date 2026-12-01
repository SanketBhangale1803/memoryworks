import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  output: "standalone",
  async headers() {
    return [
      {
        // Baseline browser hardening for every page. No script CSP here:
        // three.js and the GSAP islands rely on inline scripts.
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "X-Frame-Options", value: "DENY" },
          {
            key: "Permissions-Policy",
            value: "camera=(), microphone=(), geolocation=()",
          },
        ],
      },
    ];
  },
  async redirects() {
    return [
      {
        // OAuth callbacks and session cookies use localhost during local
        // development. Keep that canonical origin without deploying a runtime
        // middleware function for this host-only redirect. `next dev -p` and
        // `next start -p` set PORT, so a server on another port stays on it.
        source: "/:path*",
        has: [{ type: "host", value: "127.0.0.1" }],
        destination: `http://localhost:${process.env.PORT || 3000}/:path*`,
        permanent: false,
      },
      // Pages folded into the one chat, or retired with the product's
      // runbook and simulation era. Old links land somewhere useful.
      ...["/webmcp", "/ask", "/simulation", "/benchmarks", "/updates/:path*", "/runbooks/:path*"].map(
        (source) => ({ source, destination: "/workspace", permanent: false }),
      ),
      ...["/drift", "/reliability/:path*", "/admin"].map((source) => ({
        source,
        destination: "/approvals",
        permanent: false,
      })),
      { source: "/updates", destination: "/workspace", permanent: false },
      { source: "/runbooks", destination: "/workspace", permanent: false },
      { source: "/reliability", destination: "/approvals", permanent: false },
    ];
  },
};

export default nextConfig;
