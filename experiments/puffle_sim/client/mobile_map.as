   // Portrait page: the map icon sits in the stage's bottom-left corner, which the camera only shows
   // when our penguin walks there. Keep it in the bottom-left corner of the visible strip instead,
   // above the dock (updateMobileDock fills the strip's whole width), and tell the page while the map
   // is open so it can frame the whole stage. Runs after updateMobileDock, which measures the dock.
   function updateMobileMap()
   {
      var hud = this._interface.interface_mc;
      var icon = hud.icons_mc.map_mc;
      if(icon == undefined)
      {
         return;
      }
      var content = hud.content_mc;
      var open = content.load_mc != undefined && (content.logAssetLoadName == "map" || String(content.load_mc._url).indexOf("/content/map.swf") != -1);
      if(open != this.glaciarMapOpen)
      {
         this.glaciarMapOpen = open;
         fscommand("glaciarMap",open ? "1" : "0");
      }
      var dock = hud.dock_mc.__glaciarLayout;
      if(dock == undefined || dock.view == undefined)
      {
         return;
      }
      var layout = icon.__glaciarLayout;
      if(layout == undefined)
      {
         // Measured once, at the original place. (map_btn is a Button: it has no getBounds.)
         var box = icon.getBounds(icon._parent);
         if(!icon._visible || !(box.xMax > box.xMin))
         {
            return;
         }
         layout = {x:icon._x,y:icon._y,left:box.xMin,bottom:box.yMax};
         icon.__glaciarLayout = layout;
      }
      var x = layout.x;
      var y = layout.y;
      if(dock.view.cropped)
      {
         x = dock.view.left + 6 + layout.x - layout.left;
         y = dock.bottom - (dock.bottom - dock.top) * dock.view.scale - 6 - (layout.bottom - layout.y);
      }
      if(x != layout.shownX || y != layout.shownY)
      {
         layout.shownX = x;
         layout.shownY = y;
         icon._x = x;
         icon._y = y;
      }
   }
