using System;
using System.Collections.Generic;

namespace TerraInvictaMCP
{
    // Decides whether a campaign load is in progress and which verbs it refuses. It
    // touches no game or Unity type and takes every input as a plain value, so it runs
    // outside the game. Verbs.ReadLoad reads the engine for it.
    //
    // The engine builds several lookups once, from whatever game states exist, and
    // keeps them until its next clear. A read served between that clear and the
    // creation of the states therefore leaves an empty lookup behind, and campaign
    // creation dies on it.
    public sealed class LoadGuard
    {
        // The first word of every refusal. Clients match on it.
        public const string Token = "campaign_loading";

        const string Refusal = Token + ": a campaign is loading or unloading, and a "
            + "read in that window can crash the game. Nothing was run. Retry until the "
            + "error is no longer " + Token + ", then read observe: it says whether a "
            + "campaign is up, the start screen is, or the game needs a restart.";

        // A load that crashed may never finish, and then only a time bound ends the
        // wait.
        const string CrashedNote = " The game's crash handler has already run in this "
            + "process, so if this goes on, restart the game.";

        // What a client needs in order to wait. None of the three reads a template or
        // a game state:
        //   ping     a constant; how a client tells a busy game from a dead one
        //   version  two version strings, the crash flag, the name of the active scene
        //            and this guard's own state
        //   verbs    this mod's own dispatch table
        // A verb added to the table is refused during a load until it is added here.
        static readonly HashSet<string> served =
            new HashSet<string>(StringComparer.Ordinal) { "ping", "version", "verbs" };

        // Seconds a window stays open when nothing else ends it. A load took 34 to 48 s
        // where it was measured, and the MCP server waits 300 s for one. This is three
        // times that wait, so a slow disk and many mods stay inside it: ending a live
        // load can crash the game, while a late end only costs a wait. Each new sign of
        // a load starts the count again, so one phase has to outlast it.
        public const float BoundSeconds = 900f;

        // Seconds left to a window once the crash handler runs in it. The crash does
        // not end the window: any logged exception raises the flag, and the coroutine
        // that builds the campaign can run on past it, through its clear and the
        // creation of the states. This is over twice the longest load measured, and
        // short enough to wait out when the crash did kill the load.
        public const float CrashedSeconds = 120f;

        // The most that one step adds to the count. A machine that sleeps in the middle
        // of a load wakes to a clock that has jumped by hours, and those are not hours
        // of loading.
        public const float MaxStepSeconds = 60f;

        public enum Scene { Other, StartScreen, Campaign }

        // One frame of the engine. Verbs.ReadLoad says where each value comes from.
        public struct Reading
        {
            public Scene scene;
            public bool unloading;
            public bool loaded;
            public bool hasStates;
            public bool launching;
            public bool crashed;
            public int finishedFrame;
            public int frame;
            public float now;
        }

        [Flags]
        enum Signs { None = 0, Launching = 1, Unloading = 2, Building = 4, Cleared = 8 }

        Signs lastSigns;
        bool lastLoaded;
        bool lastCrashed;
        float lastNow;

        bool open;
        bool crashCounted;
        int openedFrame;
        float elapsed;
        float limit;
        int timeouts;

        public bool Open { get { return open; } }

        // How many windows the time bound has ended in this process.
        public int Timeouts { get { return timeouts; } }

        public static bool Serves(string verb)
        {
            return served.Contains(verb);
        }

        public static string Message(bool crashed)
        {
            return crashed ? Refusal + CrashedNote : Refusal;
        }

        // The signs of a load that stand in this frame.
        //
        // The teardown flag is not one on the start screen. A teardown that died leaves
        // it up until a later one completes, and the start screen has a sign of its own.
        static Signs SignsOf(Reading r)
        {
            if (r.scene == Scene.StartScreen)
                return r.launching ? Signs.Launching : Signs.None;
            Signs s = Signs.None;
            if (r.unloading) s |= Signs.Unloading;
            if (r.scene == Scene.Campaign && !r.loaded) s |= Signs.Building;
            // Only matters under a teardown flag that stuck: the loaded flag is then
            // stuck too, and the missing states are what shows a new campaign's clear.
            if (r.scene == Scene.Campaign && r.unloading && !r.hasStates)
                s |= Signs.Cleared;
            return s;
        }

        // Takes one reading and answers whether a load is in progress.
        //
        // A sign that goes up opens the window, and one that goes up in an open window
        // starts the count again with the full bound. The window ends when every sign is
        // down, or on the first of two events that can come while a sign still stands:
        //   - the load finished: the loaded flag went up, or the engine stamped a
        //     finished load with a frame later than the one the window opened in. The
        //     stamp is what shows it when the loaded flag never came down.
        //   - the time bound. The crash latch going up during the window shortens what
        //     is left of it. A latch that was already up says nothing about this load,
        //     because it never comes down.
        // A sign left standing after that does not open the window again; the next sign
        // to go up does.
        //
        // A stamp from the frame the window opened in belongs to the load before. The
        // engine raises the loaded flag at the end of one frame and stamps the load in
        // an Update of the next, and a verb of that next frame can run first and open a
        // window. A load that the window covers takes many frames, so its stamp is
        // always later.
        //
        // A finished load is not always a sound one. When the loaded flag stuck, the
        // engine stamps the next load on the first Update of its visualizer loader and
        // destroys that loader before the last startup states exist. The window then
        // ends on a campaign that stays broken and reports itself loaded. The flag only
        // sticks when a teardown died on an exception, so the crash latch is up there,
        // and that is what tells a client to restart the game.
        public bool Step(Reading r)
        {
            Signs signs = SignsOf(r);
            if ((signs & ~lastSigns) != Signs.None)
                Begin(r);
            else if (open)
            {
                elapsed += Math.Min(Math.Max(r.now - lastNow, 0f), MaxStepSeconds);
                if ((r.loaded && !lastLoaded) || r.finishedFrame > openedFrame)
                    open = false;
                else if (elapsed >= limit)
                {
                    open = false;
                    timeouts++;
                }
            }
            if (r.crashed && !crashCounted)
            {
                crashCounted = true;
                limit = Math.Min(limit, elapsed + CrashedSeconds);
            }
            if (signs == Signs.None) open = false;
            Remember(r, signs);
            return open;
        }

        // For a verb that started a load or a teardown, with a reading taken after the
        // engine call. A call that threw loads nothing, but it can leave its signs
        // standing; they are recorded here so that they do not open a window. If a
        // teardown did start under it, the clear at its end raises a new sign, and that
        // opens one. No scene load follows that clear, so only the bound ends that
        // window. A call that returned opens one even when its signs already stood.
        public void Launched(Reading r, bool threw)
        {
            if (threw) open = false;
            else Begin(r);
            Remember(r, SignsOf(r));
        }

        void Begin(Reading r)
        {
            open = true;
            elapsed = 0f;
            limit = BoundSeconds;
            openedFrame = r.frame;
            // The latch as it stood before this sign: a crash in the same frame belongs
            // to this load.
            crashCounted = lastCrashed;
        }

        void Remember(Reading r, Signs signs)
        {
            lastSigns = signs;
            lastLoaded = r.loaded;
            lastCrashed = r.crashed;
            lastNow = r.now;
        }
    }
}
