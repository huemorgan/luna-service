// The left pane shared by every mock page. To add a mock: add one line to MOCKS
// and make the page with <nav class="pane" data-page="<id>"></nav>.
(function () {
  var MOCKS = [
    { id: "models", file: "models.html", title: "Models", sub: "One place for every model Luna uses" },
  ];

  var nav = document.querySelector("nav.pane");
  if (!nav) return;
  var here = nav.getAttribute("data-page");
  var html = '<div class="brand">Luna Local mocks</div>' +
    '<div class="brand-sub">Ideas to look at, not the real app</div>' +
    '<a class="item' + (here === "index" ? " on" : "") + '" href="index.html">All mocks</a>' +
    '<div class="group">Pages</div>';
  MOCKS.forEach(function (m) {
    html += '<a class="item' + (here === m.id ? " on" : "") + '" href="' + m.file + '">' +
      m.title + "<small>" + m.sub + "</small></a>";
  });
  html += '<div class="foot">Updated 2 Dec 2026</div>';
  nav.innerHTML = html;
  window.LUNA_MOCKS = MOCKS;
})();
