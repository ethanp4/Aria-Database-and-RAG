// Ask Aria voice: the browser's Web Speech API only. Speech-to-text runs in the browser
// (SpeechRecognition / webkitSpeechRecognition); Aria's server never receives audio, only the
// text the shopper confirms. speechSynthesis reads the one-line reply. Both are feature-detected:
// without them the page hides the mic and the read-aloud toggle and works by text.
(function () {
  'use strict';

  var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  var synth = window.speechSynthesis;
  var lang = document.documentElement.lang || 'en-CA';
  if (lang.length === 2) { lang += '-CA'; }
  var current = null;

  function listen(handlers) {
    if (!Recognition) { return false; }
    stopListening();
    var recognition = new Recognition();
    recognition.lang = lang;
    recognition.interimResults = true;
    recognition.continuous = false;
    recognition.maxAlternatives = 1;
    var finalText = '';
    recognition.onresult = function (event) {
      var interim = '';
      for (var i = event.resultIndex; i < event.results.length; i++) {
        var text = event.results[i][0].transcript;
        if (event.results[i].isFinal) { finalText += text; } else { interim += text; }
      }
      if (handlers.interim) { handlers.interim((finalText + interim).trim()); }
    };
    recognition.onerror = function (event) {
      if (handlers.error) { handlers.error(event.error || 'error'); }
    };
    recognition.onend = function () {
      if (current === recognition) { current = null; }
      if (handlers.end) { handlers.end(finalText.trim()); }
    };
    current = recognition;
    try {
      recognition.start();
    } catch (e) {
      current = null;
      return false;
    }
    return true;
  }

  // stop() keeps what was heard so far (onend still delivers it); abort() would drop it
  function stopListening() {
    if (current) {
      try { current.stop(); } catch (e) { /* already stopped */ }
    }
  }

  function speak(text) {
    if (!synth || !text || !window.SpeechSynthesisUtterance) { return; }
    synth.cancel();
    var utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = lang;
    utterance.rate = 0.95;  // short and gentle (Figma script 2104:45)
    synth.speak(utterance);
  }

  function cancelSpeech() {
    if (synth && (synth.speaking || synth.pending)) { synth.cancel(); return true; }
    return false;
  }

  window.AriaVoice = {
    canListen: Boolean(Recognition),
    canSpeak: Boolean(synth && window.SpeechSynthesisUtterance),
    listen: listen,
    isListening: function () { return current !== null; },
    stopListening: stopListening,
    speak: speak,
    cancelSpeech: cancelSpeech
  };
}());
