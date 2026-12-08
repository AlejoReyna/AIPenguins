   // Mobile page (containers/web/index.html): phones skip the start banner and open the login form,
   // or the saved-penguin cards, directly. The page decides through glaciarSkipStart(); without an
   // answer (desktop, no ExternalInterface) the original flow is untouched.
   function glaciarSkipStart()
   {
      return flash.external.ExternalInterface.available && String(flash.external.ExternalInterface.call("glaciarSkipStart")) == "true";
   }
   // The same choice as the banner's login button (StartScreen.chooseNextView).
   function glaciarFirstView()
   {
      if(com.clubpenguin.login.LocalData.getSavedPlayers().length > 0)
      {
         this.gotoPlayerSelection();
      }
      else
      {
         this.gotoNewPlayer();
      }
   }
   // Every frame, tell the page which login view is showing so it can frame it on a phone:
   // "<view>" ("newplayer", "newplayer-noback", "playerlogin", "worldselection", "moreservers"),
   // "playerselection,box,left,top,right,bottom" (the cards: their layout depends on how many),
   // "<view>,error,left,top,right,bottom" while the shell's error window covers it (stage
   // coordinates), "<view>,dialog,publiccomputer|savepassword" for the remember-password prompts
   // (their full-screen dimming layer makes measured bounds useless), or "" once the login is gone. It reports only what is on screen: never the typed name,
   // the password or the saved penguins.
   function setupGlaciarLoginReport()
   {
      var owner = this;
      if(this._mc.__glaciarLogin != undefined)
      {
         this._mc.__glaciarLogin.removeMovieClip();
      }
      var watcher = this._mc.createEmptyMovieClip("__glaciarLogin",this._mc.getNextHighestDepth());
      watcher.last = "";
      watcher.ticks = 0;
      watcher.onEnterFrame = function()
      {
         var state = owner.glaciarLoginState();
         if(state != this.last)
         {
            this.last = state;
            fscommand("glaciarLogin",state);
         }
         // The page's own form covers the "new player" view; ask it a few times a second for what to do.
         if(state.indexOf("newplayer") == 0 && state.indexOf(",") == -1 && flash.external.ExternalInterface.available)
         {
            this.ticks = this.ticks + 1;
            if(this.ticks % 6 == 0)
            {
               owner.glaciarHtmlLogin();
            }
         }
      };
      watcher.onUnload = function()
      {
         if(this.last != "")
         {
            fscommand("glaciarLogin","");
         }
      };
   }
   function glaciarLoginState()
   {
      if(!this.glaciarShown(this._mc))
      {
         return "";
      }
      var view;
      var i = 0;
      while(i < this._views.length)
      {
         if(this.glaciarShown(this._views[i]))
         {
            view = this._views[i];
            break;
         }
         i++;
      }
      if(view == undefined)
      {
         return "";
      }
      var id = String(view.__constructor__.LINKAGE_ID);
      var name = id.substr(id.lastIndexOf(".") + 1).toLowerCase();
      var error = this._shell.error_window;
      if(error != undefined && error.bg != undefined && this.glaciarShown(error))
      {
         return name + ",error," + this.glaciarRect(error,0,0,error.bg._width,error.bg._height);
      }
      var prompt = this._mc.prompt;
      if(prompt != undefined && this.glaciarShown(prompt))
      {
         return name + ",dialog," + (prompt.save_btn != undefined ? "savepassword" : "publiccomputer");
      }
      if(view.back_btn != undefined && !view.back_btn._visible)
      {
         return name + "-noback";
      }
      var cards = view._currentPlayerScreen;
      if(cards != undefined && this.glaciarShown(cards))
      {
         var area = cards.getBounds(cards);
         return name + ",box," + this.glaciarRect(cards,area.xMin,area.yMin,area.xMax,area.yMax);
      }
      return name;
   }
   function glaciarShown(clip)
   {
      while(clip != undefined)
      {
         if(!clip._visible)
         {
            return false;
         }
         clip = clip._parent;
      }
      return true;
   }
   function glaciarRect(clip, left, top, right, bottom)
   {
      var from = {x:left,y:top};
      var to = {x:right,y:bottom};
      clip.localToGlobal(from);
      clip.localToGlobal(to);
      return Math.round(from.x) + "," + Math.round(from.y) + "," + Math.round(to.x) + "," + Math.round(to.y);
   }
   // HTML login (containers/web/index.html): while the "new player" form shows, the page covers it with
   // its own form and keeps at most one pending action, which ExternalInterface.call("glaciarTakeLogin")
   // hands over once: "" (nothing), "back", or "login\n<remember 0|1>\n<remember password 0|1>\n<name>\n
   // <password>". The name and password go into this form's own fields and its own button sends them,
   // so the login, its errors and the saved penguins work exactly as if they had been typed here.
   function glaciarHtmlLogin()
   {
      var form = Object(this.getView(com.clubpenguin.login.views.NewPlayer));
      var action = String(flash.external.ExternalInterface.call("glaciarTakeLogin"));
      if(form == undefined || action == "" || action == "null" || action == "undefined")
      {
         return undefined;
      }
      if(action == "back")
      {
         if(form._backBtn._visible && form._backBtn.onRelease != undefined)
         {
            form._backBtn.onRelease();
         }
         return undefined;
      }
      var parts = action.split("\n");
      if(parts.length < 5 || parts[0] != "login")
      {
         return undefined;
      }
      var rememberPassword = parts[2] == "1";
      form._usernameInputField.text = parts[3];
      form._passwordInputField.text = parts.slice(4).join("\n");
      this.glaciarCheck(form._usernameCheckClip,parts[1] == "1" || rememberPassword);
      this.glaciarCheck(form._passwordCheckClip,rememberPassword);
      if(form._loginBtn.onRelease != undefined)
      {
         form._loginBtn.onRelease();
      }
   }
   function glaciarCheck(box, on)
   {
      if(box == undefined)
      {
         return undefined;
      }
      box.gotoAndStop(!on ? 1 : box._totalframes);
      box.active = on;
   }
   // The form's own rules link, seen behind the shell's error window: AI Penguins, not Club Penguin.
   function glaciarBrandNewPlayer(view)
   {
      var rules = Object(view).rules_txt;
      if(rules != undefined)
      {
         rules.text = this._languageAbbreviation == "en" ? "AI Penguins Rules" : "Reglas de AI Penguins";
      }
   }
   // "Create a free account" opens the site's signup page when the page offers one.
   function glaciarCreateAccount()
   {
      return flash.external.ExternalInterface.available && String(flash.external.ExternalInterface.call("glaciarCreateAccount")) == "true";
   }
