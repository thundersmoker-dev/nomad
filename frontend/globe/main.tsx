import { createRoot } from "react-dom/client";
import { World } from "./World";

const airports = {
  BLR: [12.97, 77.59], GOI: [15.38, 73.83], DEL: [28.56, 77.10],
  BOM: [19.09, 72.87], DXB: [25.25, 55.36], SIN: [1.36, 103.99],
  LHR: [51.47, -0.45], HND: [35.55, 139.78],
};
const routes = [["BLR","GOI"],["DEL","DXB"],["BOM","SIN"],["DXB","LHR"],["SIN","HND"],["GOI","DEL"]] as const;
const arcs = routes.map(([from,to], i) => ({
  order: i+1, startLat: airports[from][0], startLng: airports[from][1],
  endLat: airports[to][0], endLng: airports[to][1],
  arcAlt: i === 0 ? .06 : .2, color: ["#ddf69c","#cfb4ff","#a8deff"][i%3],
}));
const host = document.getElementById("route-globe");
if (host && document.body.classList.contains("welcoming")) {
  const root = createRoot(host);
  root.render(<World data={arcs} globeConfig={{
    globeColor:"#352455", polygonColor:"rgba(220,196,255,.85)", atmosphereColor:"#b294ee",
    ambientLight:"#dfd0ff", directionalLeftLight:"#f2dcff", directionalTopLight:"#fff",
    pointLight:"#e8ffc8", arcTime:3000,
  }} />);
  document.getElementById("meet-priya")?.addEventListener("click", () => root.unmount(), {once:true});
}
