import React from "react";

export function Navbar({ brand }: { brand: string }) {
  return (
    <nav className="dashboard-nav">
      <strong>{brand}</strong>
      <a href="/">Home</a>
      <a href="/about">About</a>
      <a href="/blog/aot-rendering">Blog</a>
      <a href="/api/items">API</a>
    </nav>
  );
}
