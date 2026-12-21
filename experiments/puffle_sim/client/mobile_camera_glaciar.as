   // Reports the local avatar position for the page (navbar, dock on phones). Desktop included.
   // Lives in an engine-only class: shell.swf defines its own PuffleManager first, so a patch there never runs.
   function setupMobileCamera(shell, engine)
   {
      var owner = {_shell:shell,_engine:engine,hud:this};
      if(engine.__glaciarCamera != undefined)
      {
         engine.__glaciarCamera.removeMovieClip();
      }
      var camera = engine.createEmptyMovieClip("__glaciarCamera",engine.getNextHighestDepth());
      camera.onEnterFrame = function()
      {
         this.report();
         // interface.swf loads after the engine and may be replaced: look it up every frame.
         owner.hud._interface = _global.getCurrentInterface();
         owner.hud.updateMobileDock();
         owner.hud.updateMobileMap();
      };
      camera.report = function()
      {
         var clip = owner._engine.getPlayerMovieClip(owner._shell.getMyPlayerId());
         if(clip == undefined || !clip._visible || !clip.is_ready)
         {
            if(this.hadPlayer)
            {
               fscommand("glaciarCamera","clear");
               this.hadPlayer = false;
               this.previousClip = undefined;
            }
            return;
         }
         var point = {x:0,y:0};
         clip.localToGlobal(point);
         var x = Math.round(point.x * 10) / 10;
         var y = Math.round(point.y * 10) / 10;
         if(isNaN(x) || isNaN(y))
         {
            return;
         }
         var room = owner._shell.getCurrentRoomId();
         var reset = this.previousClip != clip || this.previousRoom != room;
         if(reset || x != this.previousX || y != this.previousY)
         {
            fscommand("glaciarCamera",String(x) + "," + String(y) + "," + (reset ? "1" : "0"));
            this.previousClip = clip;
            this.previousRoom = room;
            this.previousX = x;
            this.previousY = y;
            this.hadPlayer = true;
         }
      };
   }
