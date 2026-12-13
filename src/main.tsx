import { createRoot } from "react-dom/client";
import "./fonts.css";
import "./styles.css";
import { GameApp } from "@/game/GameApp";

createRoot(document.getElementById("root")!).render(<GameApp />);

if ("serviceWorker" in navigator && import.meta.env.PROD && (location.protocol === "https:" || location.hostname === "localhost")) {
  addEventListener("load", () => {
    navigator.serviceWorker.register(`${import.meta.env.BASE_URL}sw.js`).catch(() => {});
  });
}
