// tabs on the home page
document.querySelectorAll(".tab").forEach(b => b.onclick = () => {
  document.querySelectorAll(".tab").forEach(x => x.classList.toggle("on", x === b));
  ["login", "signup"].forEach(id => document.getElementById(id).hidden = id !== b.dataset.t);
});
// skill chips on the setup page
const box = document.getElementById("chipbox");
if (box) {
  const input = document.getElementById("chipin"), hidden = document.getElementById("skills"); let skills = [];
  const draw = () => { box.querySelectorAll(".chip").forEach(c => c.remove());
    skills.forEach((s, i) => { const c = document.createElement("span"); c.className = "chip"; c.textContent = s; c.onclick = () => { skills.splice(i, 1); draw(); }; box.insertBefore(c, input); });
    hidden.value = skills.join(","); };
  const add = () => { input.value.split(",").map(s => s.trim()).filter(s => s && !skills.includes(s)).forEach(s => skills.push(s)); input.value = ""; draw(); };
  input.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === ",") { e.preventDefault(); add(); } });
  input.form.addEventListener("submit", add, true);
  skills = (box.dataset.init || "").split(",").filter(Boolean); draw();
}
// quiz progress and unanswered check
const quiz = document.getElementById("quiz");
if (quiz) {
  const cards = [...quiz.querySelectorAll(".qcard")], answered = c => c.querySelector("input[name^=a]:checked");
  const update = () => { const n = cards.filter(answered).length; document.getElementById("bar").style.width = 100 * n / cards.length + "%"; document.getElementById("prog").textContent = n + " of " + cards.length + " answered"; };
  quiz.addEventListener("change", () => { update(); cards.forEach(c => answered(c) && c.classList.remove("miss")); }); update();
  quiz.addEventListener("submit", e => { cards.forEach(c => c.classList.toggle("miss", !answered(c))); const f = cards.find(c => !answered(c));
    if (f) { e.preventDefault(); e.stopImmediatePropagation(); f.scrollIntoView({ behavior: "smooth", block: "center" }); } }, true);
}
// full-screen loader while the AI works
document.querySelectorAll("form[data-load]").forEach(f => f.addEventListener("submit", e => {
  if (e.defaultPrevented) return; document.getElementById("loadtxt").textContent = f.dataset.load; document.getElementById("loader").hidden = false; }));
