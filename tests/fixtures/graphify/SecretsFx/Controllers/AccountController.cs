using System.Web.Mvc;
namespace SecretsFx.Controllers
{
    [Authorize]
    public class AccountController : Controller
    {
        private const string Fallback = "G0CONSTSECRET-55555";
        private readonly IUserService _users;
        public AccountController(IUserService users) { _users = users; }
        [AllowAnonymous, HttpPost]
        public ActionResult Login(string user, string pass) { var key = "G0INLINEKEY-777"; return View(); }
        [HttpGet, Route("account/profile")]
        public ActionResult Profile() { using (var db = new FxEntities()) { return View(); } }
    }
    public interface IUserService { bool Check(string u, string p); }
}
