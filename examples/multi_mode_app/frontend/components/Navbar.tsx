import React from "react";
import { Link } from "react-router-dom";

export function Navbar({ brand }: { brand: string }) {
  return (
    <nav className="dashboard-nav">
      <strong>{brand}</strong>
      <a href="/">Home</a>
      <a href="/about">About</a>
      <a href="/blog/aot-rendering">Blog</a>
      <Link to="/dashboard">Dashboard</Link>
      <a href="/api/items">API</a>
    </nav>
  );
}
