<script>
  import { onMount } from 'svelte';
  import { fade } from 'svelte/transition';
  import GridView from './lib/GridView.svelte';

  // Configuration
  const MAX_HISTORY = 24; // 20 back + 1 current + 3 forward
  const PRELOAD_COUNT = 3; // Number of artworks to keep preloaded ahead
  const COOLDOWN_DURATION = 350; // ms
  const PRELOAD_DELAY = 200; // ms between preload requests
  const NAVIGATION_ZONE_THRESHOLD = 0.33; // Configurable thirds (0.33 = 1/3)

  // State
  let gridMode = new URLSearchParams(window.location.search).get('mode') === 'grid';
  let gridRegenKey = 0;
  let artworks = [];
  let currentIndex = 0;
  let loading = true;
  let error = null;
  let artworkIDs = [];
  let seenIDs = new Set(); // Track artworks shown this session
  let isCoolingDown = false;
  let isPreloading = false;
  let preloadGeneration = 0; // Incremented on navigation resets to cancel stale preloads
  let copied = false;
  let mouseActive = false;
  let mouseIdleTimer = null;
  let artworkFlashActive = false;
  let artworkFlashTimer = null;
  let lastFlashedArtworkID = null;
  let cooldownTimer = null;
  let errorTimer = null;
  let copiedTimer = null;
  $: chevronsVisible = mouseActive || artworkFlashActive;

  // Slideshow
  const SLIDESHOW_INTERVAL = 8000; // ms
  let isSlideshowing = false;
  let _wasSlideshowingBeforeHide = false;
  let slideshowTimer = null;
  let slideshowGeneration = 0; // cancel stale ticks on pause/navigation

  function handleGlobalMouseMove(event) {
    if (event.pointerType !== 'mouse') return; // ignore touch pointer events
    if (Date.now() - lastTouchTime < 1000) return; // suppress compat mouse events fired after a touch
    mouseActive = true;
    if (mouseIdleTimer) clearTimeout(mouseIdleTimer);
    mouseIdleTimer = setTimeout(() => { mouseActive = false; }, 1000);
  }

  // Rate limiting
  let lastRequestTime = 0;
  let fetchQueue = Promise.resolve();
  const MIN_REQUEST_INTERVAL = 100;

  function showError(message) {
    error = message;
    if (errorTimer) clearTimeout(errorTimer);
    errorTimer = setTimeout(() => {
      error = null;
      errorTimer = null;
    }, 3000);
  }

  function rateLimitedFetch(url) {
    const run = async () => {
      const now = Date.now();
      const waitMs = Math.max(0, MIN_REQUEST_INTERVAL - (now - lastRequestTime));
      if (waitMs > 0) {
        await new Promise(resolve => setTimeout(resolve, waitMs));
      }
      lastRequestTime = Date.now();

      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 10000);

      try {
        const response = await fetch(url, { signal: controller.signal });
        clearTimeout(timeoutId);

        if (!response.ok) {
          throw new Error(`Failed to load: ${response.status}`);
        }

        return await response.json();
      } catch (err) {
        clearTimeout(timeoutId);
        throw err;
      }
    };

    const next = fetchQueue.then(run, run);
    fetchQueue = next.catch(() => {});
    return next;
  }

  function updateURL(objectID, replace = false) {
    if (objectID && window.history && window.history.pushState) {
      const url = new URL(window.location.href);
      url.searchParams.set('id', objectID);
      url.searchParams.delete('mode'); // always clear grid mode on artwork nav
      if (replace || isSlideshowing) {
        window.history.replaceState({ artworkID: objectID }, '', url);
      } else {
        window.history.pushState({ artworkID: objectID }, '', url);
      }
    }
  }

  function setGridURL(replace = false) {
    if (window.history && window.history.pushState) {
      const url = new URL(window.location.href);
      url.searchParams.set('mode', 'grid');
      url.searchParams.delete('id');
      if (replace) {
        window.history.replaceState({ mode: 'grid' }, '', url);
      } else {
        window.history.pushState({ mode: 'grid' }, '', url);
      }
    }
  }

  function getArtworkIDFromURL() {
    const params = new URLSearchParams(window.location.search);
    return params.get('id');
  }

  function getModeFromURL() {
    const params = new URLSearchParams(window.location.search);
    return params.get('mode');
  }

  function preloadImage(src) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(undefined);
      img.onerror = reject;
      img.src = src;
    });
  }

  // Preload manager for LCP: adds/removes a <link rel="preload" as="image"> in <head>
  function ensurePreload(href) {
    try {
      const existing = document.querySelector('link[data-preload="artflip"]');
      if (existing && existing.getAttribute('href') === href) return;
      if (existing) existing.remove();
      if (href) {
        const link = document.createElement('link');
        link.setAttribute('rel', 'preload');
        link.setAttribute('as', 'image');
        link.setAttribute('href', href);
        link.setAttribute('data-preload', 'artflip');
        // hint browser to prioritise this resource
        try { link.setAttribute('fetchpriority', 'high'); } catch (e) { /* not supported everywhere */ }
        document.head.appendChild(link);
      }
    } catch (e) {
      console.warn('Preload link management failed', e);
    }
  }

  /** @param {string | null | undefined} [objectID] */
  async function fetchSingleArtwork(objectID = null) {
    try {
      // If no ID provided, get a random one that hasn't been seen
      if (!objectID) {
        if (artworkIDs.length === 0) {
          throw new Error('No artwork IDs available');
        }
        let availableIDs = artworkIDs.filter(id => !seenIDs.has(String(id)));
        if (availableIDs.length === 0) {
          // If all seen, reset and start over
          seenIDs.clear();
          availableIDs = artworkIDs;
        }
        objectID = availableIDs[Math.floor(Math.random() * availableIDs.length)];
      }
      
      console.log(`Fetching artwork ${objectID}`);
      
      const metadataUrl = `metadata/${objectID}.json`;
      const cached = prefetchCache.get(String(objectID));
      const artworkData = cached ?? await rateLimitedFetch(metadataUrl);
      
      if (!artworkData || !artworkData.localImage) {
        throw new Error('Invalid artwork data');
      }
      
      artworkData.displayImage = `images/${artworkData.localImage}`;
      await preloadImage(artworkData.displayImage);
      
      seenIDs.add(String(objectID));
      console.log('Successfully loaded:', artworkData.title);
      
      return artworkData;
      
    } catch (err) {
      console.error('Error fetching artwork:', err);
      throw err;
    }
  }

  async function preloadNextArtworks() {
    if (isPreloading) return;
    isPreloading = true;
    const myGeneration = preloadGeneration;

    try {
      const neededCount = PRELOAD_COUNT - (artworks.length - currentIndex - 1);
      let attempts = 0;
      const MAX_ATTEMPTS = Math.max(0, neededCount) + 3;
      
      while ((artworks.length - currentIndex - 1) < PRELOAD_COUNT && attempts < MAX_ATTEMPTS) {
        attempts++;
        if (preloadGeneration !== myGeneration) break; // stale — a navigation reset happened
        try {
          await new Promise(resolve => setTimeout(resolve, PRELOAD_DELAY));
          if (preloadGeneration !== myGeneration) break; // stale
          const newArtwork = await fetchSingleArtwork();
          if (preloadGeneration !== myGeneration) break; // stale
          artworks = [...artworks, newArtwork];
          trimHistory(); // Trim after each addition
          console.log(`Preloaded artwork. Array size: ${artworks.length}, Current index: ${currentIndex}`);
        } catch (err) {
          console.warn('Failed to preload artwork:', err);
        }
      }
    } finally {
      isPreloading = false;
    }
  }

  function trimHistory() {
    if (artworks.length > MAX_HISTORY) {
      const excess = artworks.length - MAX_HISTORY;
      artworks = artworks.slice(excess);
      currentIndex = currentIndex - excess;
      console.log(`Trimmed ${excess} old artworks. Now at index ${currentIndex}/${artworks.length}`);
    }
  }

  async function nextArtwork(force = false) {
    if (isCoolingDown && !force) return;
    
    if (currentIndex < artworks.length - 1) {
      // Move to next existing artwork
      currentIndex++;
      updateURL(artworks[currentIndex].objectID);
      startCooldown();
      preloadNextArtworks(); // Ensure we have enough preloaded
    } else {
      // Need to fetch a new one
      preloadGeneration++;
      const myGeneration = preloadGeneration;
      loading = true;
      try {
        const newArtwork = await fetchSingleArtwork();
        if (preloadGeneration !== myGeneration) return;
        artworks = [...artworks, newArtwork];
        currentIndex = artworks.length - 1;
        
        trimHistory();
        updateURL(newArtwork.objectID);
        startCooldown();
        preloadNextArtworks();
      } catch (err) {
        if (preloadGeneration === myGeneration) {
          showError('Unable to load next artwork');
        }
      } finally {
        if (preloadGeneration === myGeneration) {
          loading = false;
        }
      }
    }
    if (isSlideshowing) resetSlideshowTimer();
  }

  function prevArtwork() {
    if (isCoolingDown || currentIndex <= 0) return;
    
    currentIndex--;
    updateURL(artworks[currentIndex].objectID);
    startCooldown();
    if (isSlideshowing) resetSlideshowTimer();
  }

  function startCooldown() {
    isCoolingDown = true;
    if (cooldownTimer) clearTimeout(cooldownTimer);
    cooldownTimer = setTimeout(() => {
      isCoolingDown = false;
      cooldownTimer = null;
    }, COOLDOWN_DURATION);
  }

  function resetSlideshowTimer() {
    if (!isSlideshowing) return;
    if (slideshowTimer) clearTimeout(slideshowTimer);
    const gen = ++slideshowGeneration;
    slideshowTimer = setTimeout(async () => {
      if (gen !== slideshowGeneration || !isSlideshowing) return;
      await nextArtwork();
    }, SLIDESHOW_INTERVAL);
  }

  async function startSlideshow() {
    isSlideshowing = true;
    await nextArtwork();
    resetSlideshowTimer();
  }

  function pauseSlideshow() {
    isSlideshowing = false;
    slideshowGeneration++; // invalidate any pending tick
    if (slideshowTimer) { clearTimeout(slideshowTimer); slideshowTimer = null; }
  }

  function handleVisibilityChange() {
    if (document.hidden) {
      if (isSlideshowing) {
        _wasSlideshowingBeforeHide = true;
        pauseSlideshow();
      }
    } else if (_wasSlideshowingBeforeHide) {
      _wasSlideshowingBeforeHide = false;
      isSlideshowing = true;
      resetSlideshowTimer();
    }
  }

  function toggleSlideshow() {
    if (isSlideshowing) {
      pauseSlideshow();
    } else {
      startSlideshow();
    }
  }

  let imageHoverCursor = 'default';

  function handleImagePointerMove(event) {
    if (event.pointerType !== 'mouse') {
      imageHoverCursor = 'default';
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    const ratio = (event.clientX - rect.left) / rect.width;
    if (ratio < NAVIGATION_ZONE_THRESHOLD) {
      imageHoverCursor = currentIndex > 0 ? 'pointer' : 'default';
    } else if (ratio > (1 - NAVIGATION_ZONE_THRESHOLD)) {
      imageHoverCursor = 'pointer';
    } else {
      imageHoverCursor = 'default';
    }
  }

  function handleImageClick(event) {
    const rect = event.currentTarget.getBoundingClientRect();
    const clickX = event.clientX - rect.left;
    const clickedThird = clickX / rect.width;

    if (clickedThird < NAVIGATION_ZONE_THRESHOLD) {
      event.preventDefault();
      prevArtwork();
    } else if (clickedThird > (1 - NAVIGATION_ZONE_THRESHOLD)) {
      event.preventDefault();
      nextArtwork();
    }
    // Middle third: do nothing, allow default browser behavior
  }


  function handleKeydown(event) {
    if (event.target.tagName === 'INPUT' || event.target.tagName === 'TEXTAREA') return;
    
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      prevArtwork();
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      nextArtwork();
    } else if (event.key === ' ' && !gridMode) {
      // Space = play/pause (universal media convention)
      // Skip if a button/link is focused to avoid double-firing native activation
      const tag = event.target.tagName;
      if (tag === 'BUTTON' || tag === 'A') return;
      event.preventDefault();
      toggleSlideshow();
    }
  }

  function handlePopState(event) {
    const urlID = getArtworkIDFromURL();
    const urlMode = getModeFromURL();

    if (urlMode === 'grid') {
      if (!gridMode) {
        gridMode = true;
      }
    } else {
      gridMode = false;
      if (urlID) {
        const index = artworks.findIndex(a => String(a.objectID) === String(urlID));
        if (index !== -1) {
          currentIndex = index;
        } else {
          // Artwork not in history (e.g. cleared when entering grid view) — reload it
          loading = true;
          preloadGeneration++;
          const myGeneration = preloadGeneration;
          fetchSingleArtwork(urlID).then(artwork => {
            if (preloadGeneration !== myGeneration) return;
            artworks = [artwork];
            currentIndex = 0;
            preloadNextArtworks();
          }).catch(() => {
            showError('Unable to load artwork');
          }).finally(() => {
            if (preloadGeneration === myGeneration) loading = false;
          });
        }
      } else if (artworks.length === 0) {
        // No ID in URL and no artworks — fetch a fresh random one
        loading = true;
        preloadGeneration++;
        const myGeneration = preloadGeneration;
        fetchSingleArtwork().then(artwork => {
          if (preloadGeneration !== myGeneration) return;
          artworks = [artwork];
          currentIndex = 0;
          updateURL(artwork.objectID, true);
          preloadNextArtworks();
        }).catch(() => {
          showError('Unable to load artwork');
        }).finally(() => {
          if (preloadGeneration === myGeneration) loading = false;
        });
      } else {
        updateURL(artworks[currentIndex].objectID, true);
      }
    }
  }

  function handleImageError(event) {
    console.error('Image failed to load');
    showError('Image failed to load. Please try another artwork.');
  }

  // Touch/swipe support
  let touchStartX = 0;
  let touchStartY = 0;
  let touchEndX = 0;
  let touchEndY = 0;
  const SWIPE_THRESHOLD = 60;

  let lastTouchTime = 0;

  function handleTouchStart(event) {
    lastTouchTime = Date.now();
    touchStartX = event.changedTouches[0].screenX;
    touchStartY = event.changedTouches[0].screenY;
  }

  function handleTouchEnd(event) {
    touchEndX = event.changedTouches[0].screenX;
    touchEndY = event.changedTouches[0].screenY;
    lastTouchTime = Date.now(); // reset guard from touchend, not just touchstart
    handleSwipe();
    // Ensure mouse-active state is dead after any touch — prevents compat
    // pointer events from keeping the chevrons permanently visible.
    mouseActive = false;
    if (mouseIdleTimer) { clearTimeout(mouseIdleTimer); mouseIdleTimer = null; }
  }

  function handleSwipe() {
    const diffX = touchStartX - touchEndX;
    const diffY = touchStartY - touchEndY;
    
    if (Math.abs(diffX) > SWIPE_THRESHOLD && Math.abs(diffX) > Math.abs(diffY)) {
      if (diffX > 0) {
        // Swiped left - next artwork
        nextArtwork();
      } else {
        // Swiped right - previous artwork
        prevArtwork();
      }
    }
  }

  onMount(() => {
    // Add keyboard listener
    window.addEventListener('keydown', handleKeydown);
    window.addEventListener('popstate', handlePopState);
    window.addEventListener('pointermove', handleGlobalMouseMove);
    document.addEventListener('visibilitychange', handleVisibilityChange);

    // Load initial artwork
    (async () => {
      try {
        artworkIDs = await rateLimitedFetch('artworkids.json');

        const urlID = getArtworkIDFromURL();
        const urlMode = getModeFromURL();

        if (urlID) {
          // Load specific artwork from URL
          const artwork = await fetchSingleArtwork(urlID);
          artworks = [artwork];
          currentIndex = 0;
          // If grid mode is in URL, preserve it
          if (urlMode !== 'grid') updateURL(artwork.objectID, true);
        } else {
          // Load random initial artwork
          const artwork = await fetchSingleArtwork();
          artworks = [artwork];
          currentIndex = 0;
          if (urlMode === 'grid') {
            // Preserve grid mode in URL, set anchor to this random artwork
            setGridURL(true);
          } else {
            updateURL(artwork.objectID, true);
          }
        }
        
        // Preload next artworks
        preloadNextArtworks();

        // Enter grid mode if URL requests it
        if (urlMode === 'grid') {
          gridMode = true;
        }
      } catch (err) {
        error = 'Unable to load artwork';
      } finally {
        loading = false;
      }
    })();

    return () => {
      window.removeEventListener('keydown', handleKeydown);
      window.removeEventListener('popstate', handlePopState);
      window.removeEventListener('pointermove', handleGlobalMouseMove);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      if (mouseIdleTimer) clearTimeout(mouseIdleTimer);
      if (artworkFlashTimer) clearTimeout(artworkFlashTimer);
      if (slideshowTimer) clearTimeout(slideshowTimer);
      if (cooldownTimer) clearTimeout(cooldownTimer);
      if (errorTimer) clearTimeout(errorTimer);
      if (copiedTimer) clearTimeout(copiedTimer);
    };
  });

  // Generate accessible alt text for artwork images
  function getArtworkAltText(artwork) {
    if (!artwork) return 'Artwork';
    
    let alt = artwork.title || 'Untitled artwork';
    if (artwork.artistDisplayName) {
      alt += ` by ${artwork.artistDisplayName}`;
    }
    if (artwork.objectDate) {
      alt += `, ${artwork.objectDate}`;
    }
    if (artwork.medium) {
      alt += `. ${artwork.medium}`;
    }
    return alt;
  }


  $: artwork = artworks[currentIndex];

  // Title spinning state and trigger (easter egg).
  // The animation will only run when the user clicks (or activates via Enter/Space)
  // and will respect the user's prefers-reduced-motion setting.
  let titleSpinning = false;
  let titleButtonEl = null;
  function triggerTitleSpin() {
    try {
      if (typeof window !== 'undefined' && window.matchMedia) {
        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
          return;
        }
      }
    } catch (e) {}
    if (titleButtonEl) {
      titleButtonEl.classList.remove('spinning');
      void titleButtonEl.offsetWidth;
      titleButtonEl.classList.add('spinning');
    }
    titleSpinning = true;
  }
  function handleTitleAnimationEnd(e) {
    if (e.animationName === 'spin360') {
      titleSpinning = false;
    }
  }

  // Enhanced Copy/Share button logic
  async function handleShareOrCopy() {
    const titlePart = artwork && artwork.title ? artwork.title : 'Untitled';
    const shareUrl = window.location.href;
    const shareText = `Artflip: ${titlePart}. ${shareUrl}`;
    if (navigator.share) {
      try {
        await navigator.share({
          title: titlePart,
          text: `Artflip: ${titlePart}`,
          url: shareUrl
        });
        return;
      } catch (err) {
        if (err instanceof Error && err.name === 'AbortError') return;
        // If sharing fails, fallback to clipboard
      }
    }
    // Fallback: copy to clipboard
    try {
      await navigator.clipboard.writeText(shareText);
      copied = true;
      if (copiedTimer) clearTimeout(copiedTimer);
      copiedTimer = setTimeout(() => {
        copied = false;
        copiedTimer = null;
      }, 1100);
    } catch (e) {
      showError('Unable to copy link');
    }
  }

  // Share image button logic
  async function handleShareImage() {
    if (!artwork || !artwork.displayImage || !artwork.objectID) return;
    const imageUrl = artwork.displayImage;
    const absoluteUrl = new URL(imageUrl, window.location.href).href;
    const ext = artwork.localImage ? artwork.localImage.split('.').pop().toLowerCase() : 'jpg';
    const filename = `${artwork.objectID}.${ext}`;
    const defaultMime = ext === 'png' ? 'image/png' : 'image/jpeg';
    // Try Web Share API with files
    if (typeof navigator.canShare === 'function' && typeof navigator.share === 'function') {
      try {
        const response = await fetch(absoluteUrl);
        const blob = await response.blob();
        const file = new File([blob], filename, { type: blob.type || defaultMime });
        if (navigator.canShare({ files: [file] })) {
          await navigator.share({
            files: [file],
            title: artwork.title || 'Artwork',
            text: `I found this on Artflip! ${window.location.href}`
          });
          return; // Success, do nothing else
        }
      } catch (err) {
        if (err instanceof Error && err.name === 'AbortError') return; // User cancelled
        // If sharing fails, fallback to download
      }
    }
    // Fallback: trigger download
    const link = document.createElement('a');
    link.href = absoluteUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  }

  // When artwork changes, add a preload hint for the browser (helps LCP on first visit)
  $: if (artwork && artwork.displayImage) {
    ensurePreload(artwork.displayImage);
  } else {
    ensurePreload(null);
  }

  // Ensure 'copied' resets whenever we show a different artwork
  $: if (artworks && artworks.length) {
    // when currentIndex or artworks changes, clear copied state
    copied = false;
    if (copiedTimer) {
      clearTimeout(copiedTimer);
      copiedTimer = null;
    }
  }

  // ── Grid View metadata prefetch cache ────────────────────────
  // Holds pre-parsed metadata for artworks hovered >2s. Max 5 entries;
  // oldest (first inserted) is evicted when the limit is reached.
  const PREFETCH_MAX = 5;
  const prefetchCache = new Map();

  async function handleGridPrefetch(event) {
    const id = String(event.detail);
    if (prefetchCache.has(id)) return;
    if (prefetchCache.size >= PREFETCH_MAX) {
      prefetchCache.delete(prefetchCache.keys().next().value);
    }
    try {
      const res = await fetch(`metadata/${id}.json`);
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.localImage) {
        data.displayImage = `images/${data.localImage}`;
        prefetchCache.set(id, data);
      }
    } catch {
      // best-effort — silent failure is fine
    }
  }

  async function handleGridSelect(event) {
    preloadGeneration++; // Invalidate any in-flight preloads before we start fresh
    const myGeneration = preloadGeneration;
    artworks = [];
    currentIndex = 0;
    gridMode = false;
    loading = true;
    try {
      const selected = await fetchSingleArtwork(event.detail);
      if (preloadGeneration !== myGeneration) return; // A newer navigation superseded this one
      artworks = [selected];
      currentIndex = 0;
      trimHistory();
      updateURL(selected.objectID);
      preloadNextArtworks();
    } catch (err) {
      if (preloadGeneration === myGeneration) {
        showError('Unable to load artwork');
      }
    } finally {
      if (preloadGeneration === myGeneration) loading = false;
    }
  }

  function toggleGridView() {
    if (gridMode) {
      gridMode = false;
      nextArtwork(true);
    } else {
      // Drop artwork history before entering grid view — nothing to go back to
      pauseSlideshow();
      preloadGeneration++; // Invalidate any in-flight preloads
      artworks = [];
      currentIndex = 0;
      seenIDs.clear();
      gridMode = true;
      setGridURL();
    }
  }

  // Flash chevrons briefly on each genuine artwork change as a discovery cue
  $: if (artwork && artwork.objectID !== lastFlashedArtworkID) {
    lastFlashedArtworkID = artwork.objectID;
    artworkFlashActive = true;
    if (artworkFlashTimer) clearTimeout(artworkFlashTimer);
    artworkFlashTimer = setTimeout(() => { artworkFlashActive = false; }, 1000);
  }
</script>

<main>
  <a href="#main-content" class="skip-link">Skip to artwork</a>
  
  <!-- Screen reader announcements -->
  <div class="sr-only" aria-live="polite" aria-atomic="true">
    {#if artwork && !loading}
      Now viewing: {artwork.title || 'Untitled'} {#if artwork.artistDisplayName}by {artwork.artistDisplayName}{/if}
    {/if}
  </div>

  <div class="container">
    <header aria-label="Site header">
      <div class="title-group">
  <h1>
    <button
      bind:this={titleButtonEl}
      class="title-button"
      class:spinning={titleSpinning}
      on:click={triggerTitleSpin}
      on:animationend={handleTitleAnimationEnd}
    >Artflip.</button>
  </h1>
        <p class="tagline">Public domain art</p>
      </div>

      <div class="header-actions">
        {#if gridMode}
          <button
            on:click={() => gridRegenKey++}
            class="refresh-btn grid-btn"
          >
            ⊞ New Grid
          </button>
          <button
            on:click={toggleGridView}
            class="refresh-btn"
          >
            ⌂ Home
          </button>
        {:else}
          <button
            on:click={toggleGridView}
            disabled={artworkIDs.length === 0}
            class="refresh-btn grid-btn"
          >
            ⊞ Grid View
          </button>
          <button
            on:click={toggleSlideshow}
            disabled={!isSlideshowing && (isCoolingDown || loading)}
            aria-disabled={!isSlideshowing && (isCoolingDown || loading)}
            title={isSlideshowing ? 'Pause slideshow (Space)' : 'Start slideshow (Space)'}
            class="refresh-btn"
            class:slideshow-active={isSlideshowing}
          >
            {#if loading && artwork && !isSlideshowing}
              <span class="spinner" aria-hidden="true"></span>
            {:else}
              <span class="btn-label-wrapper">
                <span class="btn-label-sizer" aria-hidden="true">⏸&#xFE0E; Pause</span>
                <span class="btn-label-text">{isSlideshowing ? '⏸︎ Pause' : '▶︎ Shuffle'}</span>
              </span>
            {/if}
            {#if isSlideshowing && artwork}
              {#key artwork.objectID}
                <div class="slideshow-progress" aria-hidden="true"></div>
              {/key}
            {/if}
          </button>
        {/if}
      </div>
    </header>

    {#if gridMode}
      <GridView artworkIDs={artworkIDs} regenKey={gridRegenKey} on:select={handleGridSelect} on:prefetch={handleGridPrefetch} />
    {:else if error}
      <div class="error" role="alert">
        <p>{error}</p>
      </div>
    {:else if artwork}
      {#key artwork.objectID}
        <article class="artwork" id="main-content" in:fade={{ duration: 400, delay: 100 }}>
          <!-- svelte-ignore a11y-click-events-have-key-events -->
          <!-- svelte-ignore a11y-no-static-element-interactions -->
          <div 
            class="image-container"
            style:cursor={imageHoverCursor}
            on:click={handleImageClick}
            on:pointermove={handleImagePointerMove}
            on:pointerleave={() => imageHoverCursor = 'default'}
            on:touchstart={handleTouchStart}
            on:touchend={handleTouchEnd}
          >
            <img 
              src={artwork.displayImage}
              alt={getArtworkAltText(artwork)}
              loading="eager"
              decoding="async"
              fetchpriority="high"
              on:error={handleImageError}
            />

            <!-- Back chevron: only visible after navigating past the first artwork -->
            {#if currentIndex > 0}
              <button
                type="button"
                class="chevron chevron-left"
                class:nav-visible={chevronsVisible}
                aria-label="Previous artwork"
                title="Previous artwork (←)"
                on:click|stopPropagation={prevArtwork}
              >
                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#2C3E50" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <polyline points="15 18 9 12 15 6"></polyline>
                </svg>
              </button>
            {/if}

            <!-- Next chevron: always visible -->
            <button
              type="button"
              class="chevron chevron-right"
              class:nav-visible={chevronsVisible}
              aria-label="Next artwork"
              title="Next artwork (→)"
              on:click|stopPropagation={nextArtwork}
            >
              <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#2C3E50" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <polyline points="9 18 15 12 9 6"></polyline>
              </svg>
            </button>
          </div>
          
          <div class="metadata">
            <h2 class="title" title={artwork.title || 'Untitled'}>{artwork.title || 'Untitled'}</h2>
            
            {#if artwork.artistDisplayName}
              <p class="artist">{artwork.artistDisplayName}</p>
            {/if}
            
            <div class="details">
              {#if artwork.objectDate}
                <p>{artwork.objectDate}</p>
              {/if}
              
              {#if artwork.medium}
                <p><strong>Medium:</strong> {artwork.medium}</p>
              {/if}

              {#if artwork.culture}
                <p><strong>Culture:</strong> {artwork.culture}</p>
              {/if}

              {#if artwork.department}
                <p class="department">{artwork.department}</p>
              {/if}
            </div>

            {#if artwork.creditLine}
              <p class="credit-line" title={artwork.creditLine}>{artwork.creditLine}</p>
            {/if}
            <div class="link-buttons">
              <div class="top-row">
                <button 
                  class="action-btn share-image-btn" 
                  on:click={handleShareImage}
                >
                  Save image
                </button>
                <button 
                  class="action-btn copy-link-btn" 
                  aria-pressed={copied}
                  on:click={handleShareOrCopy}
                >
                  {#if copied}
                    Link Copied ✓
                  {:else}
                    Share link
                  {/if}
                </button>
              </div>
              {#if artwork.objectURL}
                <a href={artwork.objectURL} target="_blank" rel="noopener noreferrer" class="action-btn museum-link">
                  View on Museum Site →
                </a>
              {/if}
            </div>
          </div>
        </article>
      {/key}
    {:else if loading}
      <div class="initial-loader" id="main-content" role="status" aria-live="polite">
        <span class="spinner" aria-hidden="true"></span>
        <p>Loading masterpiece...</p>
      </div>
    {/if}
    <footer aria-label="Site footer">
      <p class="footer-credit">
        Open access public domain art.<br>
        Artflip by <a href="https://lewisdryburgh.com/" target="_blank" rel="noopener noreferrer">Lewis Dryburgh</a>
      </p>
        <a href="https://instagram.com/artflip.me" target="_blank" rel="noopener noreferrer" class="social-link instagram-link" aria-label="Follow on Instagram">
        <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <rect x="2" y="2" width="20" height="20" rx="5" ry="5"></rect>
          <path d="M16 11.37A4 4 0 1 1 12.63 8 4 4 0 0 1 16 11.37z"></path>
          <line x1="17.5" y1="6.5" x2="17.51" y2="6.5"></line>
        </svg>
      </a>
      <a href="mailto:hello@artflip.me" class="social-link email-link" aria-label="Send us an email">
        <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"></path>
          <polyline points="22,6 12,13 2,6"></polyline>
        </svg>
      </a>
    </footer>
  </div>
</main>

<style>
  /* Screen reader only content */
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border-width: 0;
  }

  /* Skip link for keyboard navigation */
  .skip-link {
    position: absolute;
    top: -100%;
    left: 0;
    background: #000;
    color: white;
    padding: 8px;
    text-decoration: none;
    z-index: 100;
    font-weight: 600;
    opacity: 0;
  }

  .skip-link:focus {
    top: 0;
    opacity: 1;
  }

  :global(body) {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    line-height: 1.6;
    color: #333;
    background: linear-gradient(180deg, #fff 0%, #f9f9fb 100%); /* softer gradient background */
  }

  .container {
    max-width: 1000px;
    margin: 0 auto;
    padding: 1rem;
    box-sizing: border-box;
    min-height: 100vh;
  }

  header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    margin-bottom: 0.75rem;
    gap: 1rem;
  }

  .header-actions {
    display: flex;
    gap: 0.5rem;
    align-items: stretch;
    flex-shrink: 0;
  }

  .title-group {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    flex: 1;
    min-width: 0;
  }

  .title-group h1 {
    font-size: 1.4rem;
    margin: 0 0 0.15rem 0;
    font-weight: 500;
    font-family: 'Josefin Sans', sans-serif;
    color: #222;
    letter-spacing: -0.25px;
    /* enable 3D transforms and hint the browser for better performance */
    transform-style: preserve-3d;
    backface-visibility: hidden;
    will-change: transform;
  }

  /* Spinning animation on the title button (Y-axis) */
  .title-group h1 .title-button {
    background: transparent;
    border: none;
    padding: 0;
    margin: 0;
    font: inherit;
    color: inherit;
    cursor: pointer;
    -webkit-font-smoothing: inherit;
    transform-style: preserve-3d;
    user-select: none;
    -webkit-user-select: none;
    -webkit-tap-highlight-color: transparent;
  }

  .title-group h1 .title-button.spinning {
    animation: spin360 1s ease-in-out;
    transform-style: preserve-3d;
  }

  @keyframes spin360 {
    0% {
      transform: rotateY(0deg);
    }
    100% {
      transform: rotateY(360deg);
    }
  }

  .title-group .tagline {
    font-size: 0.85rem;
    margin: 0;
    font-style: italic;
    color: #555;
    font-weight: 400;
    text-align: left;
    width: 100%;
    line-height: 1.4;
  }

  .refresh-btn {
    background: #131C1D;
    color: white;
    border: none;
    border-radius: 0;
    padding: 0.6rem 1.2rem;
    font-size: 0.85rem;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.3s ease;
    user-select: none;
    -webkit-user-select: none;
    -webkit-tap-highlight-color: transparent;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.5rem;
    flex-shrink: 0;
    white-space: nowrap;
    position: relative;
    overflow: hidden;
    min-width: 8rem;
  }

  .btn-label-wrapper {
    position: relative;
    display: inline-flex;
  }

  .btn-label-sizer {
    visibility: hidden;
    pointer-events: none;
    display: block;
  }

  .btn-label-text {
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .slideshow-progress {
    position: absolute;
    bottom: 0;
    left: 0;
    height: 2px;
    width: 100%;
    background: rgba(255, 255, 255, 0.55);
    transform: scaleX(0);
    transform-origin: left;
    animation: slideshow-fill 8s linear forwards;
  }

  @keyframes slideshow-fill {
    from { transform: scaleX(0); }
    to   { transform: scaleX(1); }
  }

  .refresh-btn:hover:not(:disabled) {
    background: #333;
    transform: scale(1.04);
    box-shadow: 0 3px 8px rgba(0,0,0,0.15);
  }

  .refresh-btn:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .refresh-btn:focus-visible {
    outline: 3px solid #4A90E2;
    outline-offset: 2px;
  }

  .grid-btn {
    background: #2a3f4a;
  }

  .grid-btn:hover:not(:disabled) {
    background: #3a5566;
  }

  .spinner {
    width: 16px;
    height: 16px;
    border: 2px solid rgba(255, 255, 255, 0.3);
    border-top-color: white;
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }

  @keyframes spin {
    to { transform: rotate(360deg); }
  }

  .error, .initial-loader {
    text-align: center;
    padding: 4rem 2rem;
    margin-top: 2rem;
    background: #fff;
    border-radius: 0;
    box-shadow: 0 4px 15px rgba(0, 0, 0, 0.05);
  }

  .artwork {
    background: white;
    border-radius: 0;
    overflow: hidden;
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.07);
    display: grid;
    transition: box-shadow 0.2s ease;
  }

  .artwork:hover {
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.1);
  }

  @media (min-width: 800px) {
    .artwork {
      grid-template-columns: 1fr 1fr;
      min-width: 800px;
      width: 100%;
    }
  }

  .image-container {
    width: 100%;
    background: #f8f9fa;
    user-select: none;
    box-shadow: inset 0 0 0 1px #eee; /* faint frame */
    position: relative;
  }

  /* Navigation chevrons */
  .chevron {
    position: absolute;
    top: 50%;
    transform: translateY(-50%);
    width: 32px;
    height: 32px;
    border-radius: 50%;
    border: none;
    padding: 0;
    cursor: pointer;
    background: rgba(255, 255, 255, 0.45);
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    display: flex;
    align-items: center;
    justify-content: center;
    opacity: 0;
    pointer-events: auto;
    transition: opacity 0.25s ease, transform 0.25s ease, background 0.2s ease;
    z-index: 10;
  }

  /* Expand touch target to 44x44px without changing visual size */
  .chevron::after {
    content: '';
    position: absolute;
    inset: -6px;
  }

  .chevron-left {
    left: 12px;
  }

  .chevron-right {
    right: 12px;
  }

  .chevron.nav-visible {
    opacity: 0.65;
  }

  .chevron:hover {
    opacity: 0.95;
    background: rgba(255, 255, 255, 0.85);
    transform: translateY(-50%) scale(1.08);
  }

  .chevron:focus-visible {
    opacity: 1;
    outline: 3px solid #4A90E2;
    outline-offset: 2px;
  }

  .image-container img {
    width: 100%;
    height: 100%;
    display: block;
    object-fit: contain;
    background: #fff;
    max-height: 65vh;
  }

  .metadata {
    padding: 1rem;
    min-height: 200px;
    display: flex;
    flex-direction: column;
    height: 100%;
  }

  .title {
    font-size: 1.25rem;
    font-weight: 600;
    margin: 0 0 0.5rem 0;
    color: #111;
    line-height: 1.35;
    display: -webkit-box;
    -webkit-box-orient: vertical;
    overflow: hidden;
    -webkit-line-clamp: 3;
    line-clamp: 3;
    max-height: calc(1.35em * 3);
  }

  .artist {
    font-size: 0.95rem;
    font-weight: 500;
    color: #333;
    margin: 0 0 0.4rem 0;
  }

  .details {
    font-size: 0.85rem;
    margin-bottom: 0.5rem;
  }

  .details p {
    margin: 0.25rem 0;
    font-size: 0.85rem;
    color: #444;
    line-height: 1.4;
  }

  .details p strong {
    font-size: 0.85rem;
    font-weight: 600;
    color: #222;
  }

  .department {
    color: #777;
    font-size: 0.85rem;
    text-transform: uppercase;
    letter-spacing: 0.6px;
    margin-top: 0.25rem !important;
  }

  .credit-line {
    font-size: 0.8rem;
    color: #666;
    font-style: italic;
    margin-top: 0.5rem;
    padding-top: 0.5rem;
    padding-bottom: 0.25rem;
    border-top: 1px solid #eee;
    display: -webkit-box;
    -webkit-box-orient: vertical;
    overflow: hidden;
    -webkit-line-clamp: 5;
    line-clamp: 5;
    max-height: calc(1.5em * 5);
  }

  .action-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    color: white;
    border: none;
    text-decoration: none;
    font-weight: 600;
    font-size: 0.85rem;
    padding: 0.6rem 1rem;
    border-radius: 0;
    transition: all 0.3s ease;
    cursor: pointer;
    box-sizing: border-box;
    line-height: 1.2;
    font-family: inherit;
  }

  .action-btn:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .action-btn:focus-visible {
    outline: 3px solid #4A90E2;
    outline-offset: 2px;
  }

  .museum-link {
    background: #083555;
    box-shadow: 0 2px 6px rgba(6,42,67,0.15);
  }

  @media (hover: hover) {
    .museum-link:hover {
      background: #052238; /* slightly darker hover for museum */
      transform: scale(1.04);
      box-shadow: 0 5px 12px rgba(5,34,56,0.28);
    }
  }

  /* Container for link buttons */
  .link-buttons {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 0.5rem;
    margin-top: 0.75rem;
    margin-bottom: 0.75rem;
    width: max-content;
    align-self: center;
  }

  /* Row for share/copy buttons */
  .link-buttons .top-row {
    display: flex;
    flex-direction: row;
    gap: 0.5rem;
    width: 100%;
    justify-content: center;
  }

  .share-image-btn {
    background: #413993;
    box-shadow: 0 2px 6px rgba(86, 55, 199, 0.15);
    min-width: 110px;
  }

  @media (hover: hover) {
    .share-image-btn:hover:not(:disabled) {
      background: #342E76;
      transform: scale(1.04);
      box-shadow: 0 5px 12px rgba(53, 45, 169, 0.28);
    }
  }

  .copy-link-btn {
    background: #347c76;
    box-shadow: 0 2px 6px rgba(52,103,124,0.15);
    min-width: 110px;
  }

  .link-buttons .museum-link {
    width: 100%;
  }

  @media (hover: hover) {
    .copy-link-btn:hover:not(:disabled) {
      background: #2b6665; /* slightly darker hover for copy */
      transform: scale(1.04);
      box-shadow: 0 5px 12px rgba(43,86,102,0.28);
    }
  }

  footer {
    margin-top: 1rem;
    text-align: left;
  }

  .footer-credit {
    font-size: 0.8rem;
    font-style: italic;
    color: #666;
    text-align: left;
    margin: 0.75rem 0 0 0;
    font-weight: 300;
  }

  .social-link {
    color: #666;
    transition: all 0.3s ease;
    display: inline-block;
    margin-top: 0.5rem;
    margin-left: 0.5rem;
  }

  .social-link:first-of-type {
    margin-left: 0;
  }

  .social-link svg {
    display: block;
  }

  .social-link:focus-visible {
    outline: 3px solid #4A90E2;
    outline-offset: 2px;
  }

  .instagram-link:hover {
    color: #E4405F;
    transform: scale(1.1);
  }

  .email-link:hover {
    color: #0078D4;
    transform: scale(1.1);
  }

  /* Respect user's motion preferences */
  @media (prefers-reduced-motion: reduce) {
    *,
    *::before,
    *::after {
      animation-duration: 0.01ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: 0.01ms !important;
      scroll-behavior: auto !important;
    }
  }

  @media (max-width: 799px) {
    .container { padding: 0.5rem 0.75rem; }
    header { margin-bottom: 0.5rem; }
    .title-group h1 { font-size: 1.15rem; }
    .title-group .tagline { font-size: 0.75rem; }
    .header-actions { gap: 0.4rem; flex: 1; }
    .refresh-btn { padding: 0.5rem 0.9rem; font-size: 0.8rem; min-width: 0; flex: 1; }
  }

  @media (max-width: 480px) {
    .refresh-btn { padding: 0.5rem 0.7rem; min-width: 0; }
    .metadata { padding: 0.75rem; min-height: unset; }
    .title { font-size: 1rem; margin-bottom: 0.35rem; }
    .artist { font-size: 0.82rem; }
    .museum-link { text-align: center; }
    .details { margin-bottom: 0.35rem; }
    .details p,
    .footer-credit,
    .credit-line,
    .department {
      font-size: 0.75rem;
    }
    .details p { margin: 0.2rem 0; }
    .credit-line { margin-top: 0.35rem; padding-top: 0.35rem; }
    .link-buttons { margin-top: 0.5rem; margin-bottom: 0.5rem; gap: 0.4rem; }
    .link-buttons .top-row { gap: 0.4rem; }
    .share-image-btn, .copy-link-btn { padding: 0.5rem 0.75rem; font-size: 0.8rem; min-width: 90px; }
    .museum-link { padding: 0.5rem 0.75rem; font-size: 0.8rem; }
    .image-container img { max-height: 65vh; }
  }
</style>
