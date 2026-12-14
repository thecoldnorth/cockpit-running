/* Une date sans heure ("2026-11-04") est lue comme minuit LOCAL, pas minuit UTC.
   Sans ça, à l'ouest de Greenwich (New York), toutes les dates s'affichent un jour trop tôt. */
(function () {
  "use strict";
  var Origine = Date, jour = /^\d{4}-\d{2}-\d{2}$/;
  function DateLocale() {
    var a = Array.prototype.slice.call(arguments);
    if (!(this instanceof DateLocale)) return Origine();
    if (a.length === 1 && typeof a[0] === "string" && jour.test(a[0])) a = [a[0] + "T00:00:00"];
    return new (Function.prototype.bind.apply(Origine, [null].concat(a)))();
  }
  DateLocale.prototype = Origine.prototype;
  DateLocale.now = Origine.now; DateLocale.UTC = Origine.UTC;
  DateLocale.parse = function (s) { return typeof s === "string" && jour.test(s) ? Origine.parse(s + "T00:00:00") : Origine.parse(s); };
  window.Date = DateLocale;
})();
