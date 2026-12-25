(() => {
  const form = document.querySelector('form[data-recorder-form]') || document.querySelector('form[action="/sell.html"]');
  if (!form) return;
  const startButton = document.getElementById("start-recording");
  const stopButton = document.getElementById("stop-recording");
  const removeButton = document.getElementById("remove-proof");
  const proofInput = document.getElementById("proof");
  const preview = document.getElementById("proof-preview");
  const status = document.getElementById("recording-status");
  const timer = document.getElementById("recording-timer");
  const maxBytes = 50 * 1024 * 1024;
  const maxSeconds = 180;
  let stream = null;
  let recorder = null;
  let chunks = [];
  let timerInterval = null;
  let objectUrl = null;
  let recordingStartedAt = 0;

  function setStatus(message, tone) {
    status.textContent = message;
    status.className = tone ? `note ${tone}` : "note";
  }

  function showFile(file) {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = URL.createObjectURL(file);
    preview.src = objectUrl;
    preview.hidden = false;
    removeButton.hidden = false;
    startButton.disabled = true;
  }

  function clearRecording() {
    proofInput.value = "";
    proofInput.disabled = false;
    preview.pause();
    preview.removeAttribute("src");
    preview.load();
    preview.hidden = true;
    removeButton.hidden = true;
    startButton.disabled = false;
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = null;
    setStatus("Recording removed. You can record again or choose a video file.");
  }

  function stopTracks() {
    if (stream) {
      stream.getTracks().forEach(track => track.stop());
      stream = null;
    }
  }

  function finishCapture() {
    if (recorder && recorder.state !== "inactive") {
      stopButton.disabled = true;
      setStatus("Screen sharing stopped. Preparing your video…");
      recorder.stop();
    }
  }

  function attachRecording(blob, mediaType) {
    if (!blob.size) {
      setStatus("The recording is empty. Try recording again.", "bad");
      return;
    }
    if (blob.size > maxBytes) {
      setStatus("This recording is over 50 MB. Record a shorter clip and try again.", "bad");
      return;
    }

    const type = mediaType.toLowerCase();
    const extension = type.includes("mp4") ? "mp4" : type.includes("webm") ? "webm" : null;
    if (!extension) {
      setStatus("This browser produced an unsupported video format. Use MP4 or WebM, or upload a video file.", "bad");
      return;
    }

    try {
      const file = new File([blob], `booking-proof-${Date.now()}.${extension}`, { type: mediaType });
      const transfer = new DataTransfer();
      transfer.items.add(file);
      proofInput.files = transfer.files;
      showFile(file);
      setStatus("Recording attached to your quote. It will upload when you submit; remove it to record again.", "ok");
    } catch (error) {
      setStatus("This browser could not attach the recording automatically. Please upload a video file instead.", "bad");
    }
  }

  function recordingStopped() {
    clearInterval(timerInterval);
    timerInterval = null;
    stopTracks();
    stopButton.hidden = true;
    stopButton.disabled = false;
    timer.hidden = true;
    startButton.hidden = false;
    startButton.disabled = false;
    proofInput.disabled = false;

    const mediaType = recorder && recorder.mimeType ? recorder.mimeType : "video/webm";
    const blob = new Blob(chunks, { type: mediaType });
    chunks = [];
    recorder = null;
    attachRecording(blob, mediaType);
  }

  function formatElapsed() {
    const elapsed = Math.min(Math.floor((Date.now() - recordingStartedAt) / 1000), maxSeconds);
    const minutes = Math.floor(elapsed / 60);
    const seconds = String(elapsed % 60).padStart(2, "0");
    timer.textContent = `● REC ${minutes}:${seconds} / 3:00`;
    if (elapsed >= maxSeconds) finishCapture();
  }

  async function startCapture() {
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getDisplayMedia !== "function" ||
        typeof window.MediaRecorder !== "function") {
      setStatus("Screen recording is not supported here. Use HTTPS or localhost, or upload a video.", "bad");
      return;
    }
    if (proofInput.files.length) {
      setStatus("Remove the current video before recording another one.", "warn");
      return;
    }

    startButton.disabled = true;
    setStatus("Choose the screen or window containing your booking. Audio is not captured.");
    try {
      stream = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: 15 },
        audio: false
      });
      const videoTrack = stream.getVideoTracks()[0];
      if (!videoTrack) throw new Error("No screen video track was shared.");

      const options = { videoBitsPerSecond: 1500000 };
      if (typeof MediaRecorder.isTypeSupported === "function") {
        const supportedType = ["video/webm;codecs=vp9", "video/webm;codecs=vp8", "video/mp4"]
          .find(type => MediaRecorder.isTypeSupported(type));
        if (supportedType) options.mimeType = supportedType;
      }

      chunks = [];
      recorder = new MediaRecorder(stream, options);
      recorder.ondataavailable = event => {
        if (event.data && event.data.size) chunks.push(event.data);
      };
      recorder.onerror = () => {
        setStatus("The browser could not record this screen. Try again or upload a video.", "bad");
        finishCapture();
      };
      recorder.onstop = recordingStopped;
      videoTrack.addEventListener("ended", finishCapture, { once: true });
      recorder.start(1000);

      recordingStartedAt = Date.now();
      formatElapsed();
      timerInterval = setInterval(formatElapsed, 1000);
      startButton.hidden = true;
      stopButton.hidden = false;
      proofInput.disabled = true;
      timer.hidden = false;
      setStatus("Recording screen video only. Use the browser’s Stop sharing control to return; the clip will attach automatically.");
    } catch (error) {
      stopTracks();
      startButton.disabled = false;
      proofInput.disabled = false;
      if (error.name === "NotAllowedError") {
        setStatus("Screen sharing was cancelled or blocked. Allow sharing and try again, or upload a video.", "bad");
      } else {
        setStatus("Could not start screen recording. Use HTTPS or localhost, then try again or upload a video.", "bad");
      }
    }
  }

  startButton.addEventListener("click", startCapture);
  stopButton.addEventListener("click", finishCapture);
  removeButton.addEventListener("click", clearRecording);
  proofInput.addEventListener("change", () => {
    const file = proofInput.files[0];
    if (!file) return;
    if (!file.type.startsWith("video/") || file.size > maxBytes) {
      proofInput.value = "";
      setStatus("Choose a video file no larger than 50 MB.", "bad");
      return;
    }
    showFile(file);
    setStatus("Video attached. Remove it to choose another recording.", "ok");
  });
  form.addEventListener("submit", event => {
    if (recorder && recorder.state !== "inactive") {
      event.preventDefault();
      setStatus("Stop screen sharing before submitting your quote.", "warn");
    }
  });
  window.addEventListener("beforeunload", stopTracks);

  if (!navigator.mediaDevices?.getDisplayMedia || !window.MediaRecorder) {
    startButton.hidden = true;
    setStatus("Recording isn't available in this browser. Start your phone's screen recorder, show the code above, open your booking app, mask sensitive details, then upload the video below (max 50 MB).", "warn");
  }
})();