/* CentralBrain code graph (3.10.0). Uses vendored vis-network. No CDN, no inline JS. */
(function () {
  "use strict";

  function boot() {
    var mount = document.getElementById("code-graph");
    var raw = document.getElementById("code-graph-data");
    if (!mount || !raw || typeof vis === "undefined") {
      return;
    }
    var spec;
    try {
      spec = JSON.parse(raw.textContent);
    } catch (err) {
      mount.textContent = "Could not load the graph.";
      return;
    }
    var nodes = new vis.DataSet((spec.nodes || []).map(function (n) {
      var item = {
        id: n.id,
        label: n.label || n.id,
        title: n.title || n.label || n.id,
        group: n.kind || "entity",
        url: n.url || ""
      };
      if (n.path) {
        item.color = { background: "#f6c23e", border: "#dda20a" };
        item.borderWidth = 3;
        item.font = { color: "#3a2a00" };
      }
      return item;
    }));
    var edges = new vis.DataSet((spec.edges || []).map(function (e, i) {
      return {
        id: e.id || ("e" + i),
        from: e.from,
        to: e.to,
        label: e.label || e.kind || "",
        arrows: e.arrows || "to",
        color: e.path
          ? { color: "#dda20a", highlight: "#c4920a" }
          : { color: "#858796" },
        width: e.path ? 3 : 1,
        font: { size: 11, align: "middle", strokeWidth: 3 }
      };
    }));
    var count = (spec.nodes || []).length;
    var network = new vis.Network(mount, { nodes: nodes, edges: edges }, {
      interaction: { hover: true, tooltipDelay: 120, navigationButtons: false },
      physics: {
        enabled: count > 0 && count <= 80,
        stabilization: { iterations: Math.min(200, 40 + count * 2) }
      },
      nodes: { shape: "box", margin: 8, font: { size: 13 }, borderWidth: 1 },
      edges: { smooth: { type: "dynamic" }, selectionWidth: 2 },
      groups: {
        controller: { color: { background: "#cfe2ff", border: "#6ea8fe" } },
        class: { color: { background: "#e2d9f3", border: "#a98eda" } },
        method: { color: { background: "#d1e7dd", border: "#75b798" } },
        interface: { color: { background: "#fde2ff", border: "#d63384" } },
        db_table: { color: { background: "#fff3cd", border: "#ffcd39" } },
        db_context: { color: { background: "#ffe5d0", border: "#fd7e14" } },
        api_endpoint: { color: { background: "#f8d7da", border: "#e35d6a" } },
        file: { color: { background: "#e9ecef", border: "#adb5bd" } },
        config_key: { color: { background: "#d6f5f5", border: "#4dd0e1" } }
      }
    });
    network.on("click", function (params) {
      if (!params.nodes.length) {
        return;
      }
      var node = nodes.get(params.nodes[0]);
      if (node && node.url) {
        window.location.assign(node.url);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
