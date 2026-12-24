using System;
using System.Collections.Generic;
using System.Reflection;
using HarmonyLib;
using Newtonsoft.Json.Linq;
using Unity.Entities;
using PavonisInteractive.TerraInvicta;
using PavonisInteractive.TerraInvicta.Tasks;
using PavonisInteractive.TerraInvicta.Systems.GameTime;

namespace TerraInvictaMCP
{
    // The clock hold for AI planning. When a tick would cross into a new day while
    // AI factions still have planning tasks left, SimulationTimeTick latches a hold,
    // starts a catch-up planning pass and withholds time until the tasks are gone.
    // The pause flag stays false and no prompt is raised, so without these reads the
    // clock stops with nothing to explain it.
    //
    // Reached by reflection, because older game versions have neither the latch nor
    // IsAIProcessing and this DLL loads on them too. Supported is false there, and
    // everything here then does nothing.
    internal static class AiHold
    {
        static readonly FieldInfo Latch =
            AccessTools.DeclaredField(typeof(SimulationTimeTick), "isHoldingForAIProcessing");
        static readonly MethodInfo Processing =
            AccessTools.DeclaredPropertyGetter(typeof(AIDailyFactionPlanner), "IsAIProcessing");
        static readonly FieldInfo PendingTasks =
            AccessTools.DeclaredField(typeof(AIDailyFactionPlanner), "pendingTaskCount");
        static readonly FieldInfo Factions =
            AccessTools.DeclaredField(typeof(AIDailyFactionPlanner), "AIFactions");

        static bool Supported
        {
            get { return Latch != null && Processing != null; }
        }

        // The latch alone is not a hold: it stays set after the last task until the
        // next tick clears it.
        internal static bool Active
        {
            get { return Supported && Verbs.Safe<bool>(ReadActive, false); }
        }

        // {active, pendingTasks, todo} for query.time. Null on a game version with no
        // hold; a single key is null when its read failed, which is the ordinary case
        // before a campaign has initialized the planner.
        internal static JToken Block()
        {
            if (!Supported) return JValue.CreateNull();
            var o = new JObject();
            o["active"] = Read(delegate { return ReadActive(); });
            o["pendingTasks"] = Read(delegate
            {
                return (int)PendingTasks.GetValue(AIDailyFactionPlanner.singleton);
            });
            o["todo"] = Read(delegate { return Todo(); });
            return o;
        }

        static JToken Read(Func<JToken> read)
        {
            return Verbs.Safe<JToken>(read, JValue.CreateNull());
        }

        // Throws when the tick or the planner is not there; every caller reads it
        // through Safe.
        static bool ReadActive()
        {
            object tick = World.Active.GetExistingManager<SimulationTimeTick>();
            return (bool)Latch.GetValue(tick)
                && (bool)Processing.Invoke(AIDailyFactionPlanner.singleton, null);
        }

        static int Todo()
        {
            int count = 0;
            foreach (TIFactionState f in
                (TIFactionState[])Factions.GetValue(AIDailyFactionPlanner.singleton))
                count += f.factionEarlyToDoList.Count + f.factionLateToDoList.Count;
            return count;
        }

        // FactionOperationsLoop checks its index against the faction count, waits, and
        // only then indexes AIFactions. A planner rebuild that shrinks the array during
        // the wait makes the last index throw, and an unhandled exception in a
        // coroutine reaches the game's crash handler.
        //
        // Not installed on a game version without the hold. The loop there indexes
        // straight after its check, so it cannot go out of range that way, and it runs
        // the planning itself inside MoveNext, so this finalizer would swallow real
        // planning errors.
        internal static void Install(Harmony harmony)
        {
            if (!Supported) return;
            try
            {
                MethodInfo loop = AccessTools.DeclaredMethod(typeof(AIDailyFactionPlanner),
                    "FactionOperationsLoop", new Type[] { typeof(bool) });
                // Follows the iterator the method creates, so the compiler's name for
                // that class is never spelled out.
                MethodInfo moveNext = AccessTools.EnumeratorMoveNext(loop);
                if (moveNext == null)
                {
                    Main.Log.Log("WARNING: AIDailyFactionPlanner.FactionOperationsLoop not "
                        + "found; a planner rebuild can crash a planning pass.");
                    return;
                }
                harmony.Patch(moveNext,
                    finalizer: new HarmonyMethod(typeof(AiHold), nameof(LoopFinalizer)));
            }
            catch (Exception e)
            {
                Main.Log.Log("WARNING: patching AIDailyFactionPlanner.FactionOperationsLoop "
                    + "failed: " + e.Message);
            }
        }

        // Ends the loop where it stands. Its faction array access is the only thing in
        // MoveNext that throws this type, and it runs before the next task is taken, so
        // pendingTaskCount stays balanced and every task not yet taken stays on its
        // faction's to-do list.
        //
        // loopActive stays true, which stops the scheduled passes. The next day change
        // that finds a task left calls FactionOperations(true), which ignores the flag
        // and clears it when its pass ends. If no task was left when the loop ended,
        // the lists fill again at the start of the next day, and the day change after
        // that one restarts planning.
        //
        // It returns Exception because a void finalizer cannot suppress one. The cost
        // falls on every other exception: Harmony throws what is returned here as a new
        // throw, so the log loses the original stack trace inside this MoveNext.
        static Exception LoopFinalizer(Exception __exception, ref bool __result)
        {
            if (!(__exception is IndexOutOfRangeException)) return __exception;
            __result = false;
            Main.Log.Log("ended an AI planning pass because the faction list shrank under "
                + "it; a later day change restarts planning");
            return null;
        }

        // Called after a planner rebuild. The rebuild reorders AIFactions, so the
        // catch-up pass already running can miss a faction, and a pass that ends with
        // tasks left under a set latch has nothing to restart it: the engine starts one
        // only when it sets the latch.
        //
        // Safe over a pass that is still running, which is how the engine itself calls
        // it, because each pass takes tasks off the shared lists and skips an empty
        // one. Safe while paused, because the pass is a Unity coroutine and does not
        // wait for game time.
        internal static void FinishDay(AIDailyFactionPlanner planner)
        {
            if (Active) planner.FactionOperations(true);
        }
    }
}
