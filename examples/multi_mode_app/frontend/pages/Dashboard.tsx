import React, { useState } from "react";
import Image from "shetabpy/image";
import "../styles.css";
import { Navbar } from "../components/Navbar";

interface DashboardProps {
  brand: string;
  user: string;
  items: Array<{ id: number; name: string }>;
}

export default function Dashboard({ brand, user, items }: DashboardProps) {
  const [selected, setSelected] = useState<string>(items[0]?.name ?? "None");

  return (
    <div className="dashboard-shell">
      <Navbar brand={brand} />
      <Image
        src="/images/shetab-banner.png"
        alt="ShetabPy Banner"
        width={640}
        sizes="(max-width: 768px) 100vw, 640px"
        placeholder="blur"
      />
      <h1>Dashboard for {user}</h1>
      <p>Active item: {selected}</p>
      <ul>
        {items.map((item) => (
          <li key={item.id}>
            <button type="button" onClick={() => setSelected(item.name)}>
              {item.name}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}
