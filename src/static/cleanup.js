(function() {
    console.log("GSD HUD cleanup: clearing local board cache...");
    localStorage.removeItem('vib_v5');
    console.log("Local board cache cleared. Reloading interface.");
    window.location.reload();
})();
